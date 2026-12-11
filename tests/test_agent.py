import base64
import json
import os
import pathlib
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))
import glimpse_agent as A  # noqa: E402


def test_claude_transcript_parsing():
    rows = A.parse_claude_line({"type": "user", "message": {"role": "user", "content": "hello"}})
    assert rows == [("user", "hello", {})]
    rows = A.parse_claude_line({"type": "assistant", "message": {"content": [
        {"type": "thinking", "thinking": "x"},
        {"type": "text", "text": "hi there"},
        {"type": "tool_use", "name": "Bash", "input": {"command": "ls -la"}}]}})
    assert rows[0] == ("assistant", "hi there", {})
    assert rows[1][0] == "tool" and rows[1][1] == "Bash: ls -la"
    rows = A.parse_claude_line({"type": "user", "message": {"content": [
        {"type": "tool_result", "content": [{"type": "text", "text": "out"}], "is_error": True}]}})
    assert rows == [("result", "out", {"error": True})]
    assert A.parse_claude_line({"type": "user", "isSidechain": True, "message": {"content": "x"}}) == []
    rows = A.parse_claude_line({"type": "user", "message": {"content":
                                "<command-name>/model</command-name><command-args></command-args>"}})
    assert rows == [("system", "/model", {})]


def test_codex_rollout_parsing():
    ev = lambda p: {"type": "event_msg", "payload": p}  # noqa: E731
    assert A.parse_codex_line(ev({"type": "item_completed", "item": {
        "type": "UserMessage", "content": [{"type": "text", "text": "do it"}]}})) == [("user", "do it", {})]
    assert A.parse_codex_line(ev({"type": "item_completed", "item": {
        "type": "AgentMessage", "content": [{"type": "Text", "text": "done"}]}})) == [("assistant", "done", {})]
    rows = A.parse_codex_line(ev({"type": "item_completed", "item": {
        "type": "CommandExecution", "command": ["/bin/zsh", "-lc", "pwd"], "aggregated_output": "/x\n",
        "exit_code": 0}}))
    assert rows[0] == ("tool", "Shell: pwd", {"tool": "Shell"}) and rows[1][1] == "/x"
    assert A.parse_codex_line(ev({"type": "task_complete", "last_agent_message": "ok", "error": None})) == \
        [("@done", "ok", {})]
    assert A.parse_codex_line(ev({"type": "task_complete", "error": {"message": "stream closed"}}))[0][0] == "@error"


def test_codex_rollout_response_items_are_the_conversation():
    """codex since 2026-12 records messages only as response items; item_completed then has the tool
    calls. The chat must show the messages, drop codex's own bookkeeping, and not show a message twice
    when the rollout records it both ways."""
    def msg(role, text, phase=None):
        d = {"type": "response_item", "payload": {"type": "message", "role": role,
                                                  "content": [{"type": "output_text", "text": text}]}}
        if phase:
            d["payload"]["phase"] = phase
        return d
    assert A.parse_codex_line(msg("user", "继续")) == [("user", "继续", {})]
    assert A.parse_codex_line(msg("assistant", "好的", "final_answer")) == [("assistant", "好的", {})]
    # progress notes are messages too; codex's own injected context is not
    assert A.parse_codex_line(msg("assistant", "我先看看进度", "commentary")) == [("assistant", "我先看看进度", {})]
    assert A.parse_codex_line(msg("user", '<codex_internal_context source="goal"> keep going')) == []
    assert A.parse_codex_line(msg("developer", "<turn_aborted> The previous turn was interrupted")) == []
    assert A.parse_codex_line(msg("user", "<environment_context>\n  <cwd>/x</cwd>\n</environment_context>")) == []
    assert A.parse_codex_line(msg("user", "# AGENTS.md instructions for /x\n\n<INSTRUCTIONS>\nbe nice\n</INSTRUCTIONS>")) == []
    assert A.parse_codex_line(msg("user", "# AGENTS.md instructions 怎么写？"))[0][1] == "# AGENTS.md instructions 怎么写？"
    # the same message recorded twice in a row (response item, then the item_completed copy) is one row
    s = A.Session.__new__(A.Session)
    s._codex_note = None
    rows = []
    for d in (msg("assistant", "我先看看进度", "commentary"), msg("assistant", "我先看看进度", "commentary"),
              msg("assistant", "做完了", "final_answer"),
              {"type": "event_msg", "payload": {"type": "item_completed", "item": {
                  "type": "AgentMessage", "content": [{"type": "text", "text": "做完了"}]}}},
              {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "做完了"}}):
        rows += s.codex_rows(d)
    assert [(r, t) for r, t, e in rows] == [("assistant", "我先看看进度"), ("assistant", "做完了"), ("@done", "")]


def test_codex_parser_on_real_rollouts():
    """Parse the newest local rollout files (if any) without exceptions."""
    import glob
    files = sorted(glob.glob(os.path.expanduser("~/.codex/sessions/*/*/*/*.jsonl")))[-5:]      # the official app's: read only
    n = 0
    for f in files:
        with open(f) as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                n += len(A.parse_codex_line(d))
    assert n >= 0


def test_tail_incremental(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text('{"a":1}\n{"b"')
    t = A.Tail(str(p))
    assert t.read() == [{"a": 1}]
    with open(p, "a") as f:
        f.write(':2}\n')
    assert t.read() == [{"b": 2}]
    assert t.read() == []


def test_prepare_claude_argv_merges_hooks(tmp_path):
    base = tmp_path / "s.json"
    base.write_text(json.dumps({"env": {"X": "1"}, "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "u"}]}]}}))
    argv, path = A.prepare_claude_argv(["claude", "--settings", str(base), "--model", "opus"], "abc", str(tmp_path))
    assert argv[0] == "claude" and argv[1] == "--settings" and argv[2] == path and argv[3:] == ["--model", "opus"]
    merged = json.load(open(path))
    assert merged["env"] == {"X": "1"}
    assert len(merged["hooks"]["Stop"]) == 2           # user's hook kept + ours
    assert set(A.CLAUDE_HOOK_EVENTS) <= set(merged["hooks"])
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"


def test_replay_offsets():
    class D:
        sdir = None
    s = A.Session(D(), "s1", "shell", "n", "/", [], 80, 24)
    s.ring = bytearray(b"0123456789")
    s.ring_start = 100
    r = s.d and A.Daemon.replay(None, s, 105, None)
    assert r["off"] == 105 and r["end"] == 110 and not r["reset"]
    assert A.base64.b64decode(r["d"]) == b"56789"
    r = A.Daemon.replay(None, s, 50, None)        # older than ring -> from ring start, reset
    assert r["off"] == 100 and r["reset"]
    r = A.Daemon.replay(None, s, None, None)
    assert r["reset"] and r["end"] == 110


def test_hook_relay_command_is_valid_python():
    cmd = A.hook_command()
    import shlex
    parts = shlex.split(cmd)
    assert parts[1] == "-c"
    compile(parts[2], "relay", "exec")


@pytest.fixture
def sock_dir():
    # macOS caps a unix socket path at 104 bytes: pytest's tmp_path is too long
    import shutil
    import tempfile
    d = tempfile.mkdtemp(prefix="gl", dir="/tmp")
    yield d
    shutil.rmtree(d, ignore_errors=True)


def test_hook_command_carries_its_session(tmp_path, sock_dir):
    # claude's own background daemon runs later sessions with the env of the session that started it: the
    # hook must report to the session whose settings file it is in, not to $GLIMPSE_SID
    import shlex
    import socket
    import subprocess
    import threading
    sock = os.path.join(sock_dir, "a.sock")
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(sock)
    srv.listen(1)
    got = []

    def serve():
        c, _ = srv.accept()
        b = b""
        while b"\n" not in b:
            b += c.recv(65536)
        got.append(json.loads(b))
        c.sendall(b'{"t":"ok"}\n')
        c.close()
    th = threading.Thread(target=serve)
    th.start()
    cmd = A.hook_command(sock, "abc123")
    assert shlex.split(cmd)[3:] == [sock, "abc123"]
    env = dict(os.environ, GLIMPSE_SID="other1", GLIMPSE_SOCK=str(tmp_path / "nope.sock"))
    subprocess.run(cmd, shell=True, input=b'{"hook_event_name":"Stop"}', env=env, timeout=20)
    th.join(5)
    srv.close()
    assert got and got[0]["sid"] == "abc123" and got[0]["ev"]["hook_event_name"] == "Stop"
    argv, path = A.prepare_claude_argv(["claude"], "abc123", str(tmp_path), sock=sock)
    hook = json.load(open(path))["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert shlex.split(hook)[3:] == [sock, "abc123"]


def _close_daemon(d):
    d.lsock.close()
    if d.lock_fd is not None:
        os.close(d.lock_fd)


def test_second_daemon_refuses_to_start(tmp_path, sock_dir, monkeypatch):
    monkeypatch.setattr(A, "DAEMON_LOCK_WAIT", 0.1)
    sock = os.path.join(sock_dir, "agent.sock")
    d1 = A.Daemon(sock, str(tmp_path))
    d1.listen()
    try:
        assert d1.lock_fd is not None
        with pytest.raises(RuntimeError):
            A.Daemon(sock, str(tmp_path)).listen()          # lock held
        os.unlink(sock)                                     # path gone, first daemon still alive
        with pytest.raises(RuntimeError):
            A.Daemon(sock, str(tmp_path)).listen()          # still refused: no second set of sessions
    finally:
        _close_daemon(d1)
    d3 = A.Daemon(sock, str(tmp_path))                      # first one gone: a stale socket file is fine
    d3.listen()
    _close_daemon(d3)


def test_sock_free_keeps_a_socket_it_cannot_check(tmp_path, monkeypatch):
    p = tmp_path / "agent.sock"
    p.write_text("")

    def denied(addr, timeout=None):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(A, "connect", denied)
    with pytest.raises(RuntimeError):
        A.sock_free(str(p))
    assert p.exists()                                       # EPERM may hide a live daemon: not removed

    def refused(addr, timeout=None):
        raise ConnectionRefusedError(61, "Connection refused")
    monkeypatch.setattr(A, "connect", refused)
    A.sock_free(str(p))
    assert not p.exists()


def test_daemon_binds_its_socket_again_when_the_path_is_gone(tmp_path, sock_dir):
    sock = os.path.join(sock_dir, "agent.sock")
    d = A.Daemon(sock, str(tmp_path))
    d.listen()
    try:
        d.check_sock()                                      # nothing to do
        os.unlink(sock)
        d.check_sock()
        assert os.path.exists(sock) and os.stat(sock).st_ino == d.sock_ino
        A.connect(sock, timeout=1).close()                  # reachable again
    finally:
        _close_daemon(d)


class FakeDaemon:
    sdir = None
    sock_name = "@glimpse-test"
    approval_wait = 600

    def __init__(self):
        self.memory = A.Memory(self)      # disabled: capture() is a no-op
        self.sent = []

    def send(self, c, obj):
        self.sent.append((c, obj))

    def send_subs(self, s, obj):
        pass

    def broadcast(self, obj):
        pass

    def event(self, s, ev):
        pass

    def later(self, delay, fn):
        pass


def _session(kind="claude"):
    d = FakeDaemon()
    s = A.Session(d, "s1", kind, "n", "/", [], 80, 24)
    s.event = lambda *a, **k: None
    return d, s


PERM_EV = {"hook_event_name": "PermissionRequest", "session_id": "abc", "tool_name": "Bash",
           "tool_input": {"command": "rm -rf build"},
           "permission_suggestions": [{"type": "addRules", "rules": [{"toolName": "Bash"}], "behavior": "allow",
                                       "destination": "session"}]}


def test_permission_request_waits_and_allow_always_returns_rules():
    d, s = _session()
    waiter = object()
    assert s.on_hook(dict(PERM_EV), waiter) is True          # hook client must block
    assert s.status == "waiting" and s.pending["tool"] == "Bash" and s.pending["can_always"]
    assert "suggestions" not in s.info()["pending"]           # rules never leave the daemon
    assert s.resolve_pending("always")
    (c, msg), = d.sent
    assert c is waiter
    dec = msg["out"]["hookSpecificOutput"]["decision"]
    assert dec["behavior"] == "allow" and dec["updatedPermissions"][0]["rules"][0]["toolName"] == "Bash"
    assert s.pending is None and s.status == "running"


def test_permission_deny_and_terminal_fallback():
    d, s = _session()
    s.on_hook(dict(PERM_EV), "w1")
    s.resolve_pending("deny")
    assert d.sent[-1][1]["out"]["hookSpecificOutput"]["decision"]["behavior"] == "deny"
    s.on_hook(dict(PERM_EV), "w2")
    s.user_input()                                            # a key press hands it to claude's dialog
    assert d.sent[-1] == ("w2", {"t": "ok", "out": None}) and s.pending is None


def test_same_request_again_supersedes_old_one():
    d, s = _session()
    s.on_hook(dict(PERM_EV), "w1")
    s.on_hook(dict(PERM_EV), "w2")                             # same tool + input asked again
    assert d.sent[0] == ("w1", {"t": "ok", "out": None})       # the stale hook gets released
    assert s.pending_waiter == "w2" and s.info()["pending_count"] == 1


def test_parallel_pendings_keyed_by_id():
    d, s = _session()
    s.on_hook(dict(PERM_EV), "w1")
    s.on_hook(dict(PERM_EV, tool_input={"command": "ls"}), "w2")
    info = s.info()
    assert info["pending_count"] == 2 and info["pending"]["summary"] == "Bash: rm -rf build"   # oldest shown
    assert "waiter" not in info["pending"] and "match" not in info["pending"]
    json.dumps(info)
    # PostToolUse of the second call resolves only that one
    s.on_hook({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}})
    assert d.sent == [("w2", {"t": "ok", "out": None})]
    assert s.pending_waiter == "w1" and s.status == "waiting"
    # a different tool input does not resolve anything
    s.on_hook({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "pwd"}})
    assert s.info()["pending_count"] == 1
    # approving by id answers the right hook
    pid = s.pending["id"]
    s.on_hook(dict(PERM_EV, tool_input={"command": "make"}), "w3")
    assert s.resolve_pending("allow", pid=pid)
    assert d.sent[-1][0] == "w1" and d.sent[-1][1]["out"]["hookSpecificOutput"]["decision"]["behavior"] == "allow"
    assert s.pending_waiter == "w3" and s.status == "waiting"


def test_drop_releases_pendings_of_that_client_only():
    import socket
    d = A.Daemon.__new__(A.Daemon)
    d.sessions, d.clients, d.timers = {}, set(), []
    d.sel = type("Sel", (), {"modify": lambda *x: None, "unregister": lambda *x: None})()
    d.approval_wait = 600
    d.broadcast = lambda obj: None
    s = A.Session(d, "s1", "claude", "n", "/", [], 80, 24)
    s.event = lambda *a, **k: None
    d.sessions["s1"] = s
    socks = [socket.socketpair() for _ in range(2)]
    c1, c2 = A.Client(socks[0][0]), A.Client(socks[1][0])
    d.clients = {c1, c2}
    s.on_hook(dict(PERM_EV), c1)
    s.on_hook(dict(PERM_EV, tool_input={"command": "ls"}), c2)
    A.Daemon.drop(d, c1)
    assert s.info()["pending_count"] == 1 and s.pending_waiter is c2
    for a, b in socks:
        a.close()
        b.close()


def test_stop_releases_pending_and_sets_idle():
    d, s = _session()
    s.on_hook(dict(PERM_EV), "w1")
    s.on_hook({"hook_event_name": "Stop", "last_assistant_message": "all done"})
    assert s.pending is None and s.status == "idle" and s.preview == "all done"


def test_claude_key_goes_into_settings_not_env(tmp_path):
    base = tmp_path / "s.json"
    base.write_text(json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": "old", "ANTHROPIC_BASE_URL": "u"}}))
    argv, path = A.prepare_claude_argv(["claude", "--settings", str(base)], "x", str(tmp_path),
                                       {"ANTHROPIC_AUTH_TOKEN": "new"})
    env = json.load(open(path))["env"]
    assert env == {"ANTHROPIC_AUTH_TOKEN": "new", "ANTHROPIC_BASE_URL": "u"}


def test_usage_tracking_claude_dedupes_message_ids():
    _, s = _session()
    s.tail_kind = "claude"
    line = {"type": "assistant", "message": {"id": "m1", "model": "claude-x", "usage": {
        "input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 20}}}
    s.track_usage(line)
    s.track_usage(line)               # same message id written once per content block
    u = s.usage
    assert (u["input"], u["output"], u["cache_read"], u["cache_write"]) == (10, 5, 100, 20)
    assert u["context_used"] == 130 and u["model"] == "claude-x"


def test_usage_tracking_ignores_claudes_synthetic_messages():
    # an API error / interrupted turn: claude writes an assistant line with model "<synthetic>" and zero usage
    _, s = _session()
    s.tail_kind = "claude"
    s.track_usage({"type": "assistant", "message": {"id": "m1", "model": "claude-sonnet-4-5",
                                                     "usage": {"input_tokens": 5, "cache_read_input_tokens": 1000, "output_tokens": 7}}})
    s.track_usage({"type": "assistant", "message": {"id": "m2", "model": "<synthetic>",
                                                     "usage": {"input_tokens": 0, "output_tokens": 0}}})
    assert s.usage["model"] == "claude-sonnet-4-5" and s.usage["context_used"] == 1005 and s.usage["turns"] == 1


def test_usage_tracking_codex_token_count():
    _, s = _session("codex")
    s.tail_kind = "codex"
    s.track_usage({"type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 50},
        "last_token_usage": {"input_tokens": 900, "output_tokens": 20},
        "model_context_window": 258400}}})
    u = s.usage
    assert u["input"] == 600 and u["cache_read"] == 400 and u["output"] == 50
    assert u["context_window"] == 258400 and u["context_used"] > 0


def test_lone_surrogate_does_not_crash_send():
    import socket
    a, b = socket.socketpair()
    d = A.Daemon.__new__(A.Daemon)
    c = A.Client(a)
    d.clients = {c}
    d.sel = type("Sel", (), {"modify": lambda *x: None, "unregister": lambda *x: None})()
    A.Daemon.send(d, c, {"t": "chat", "text": json.loads('"bad \\ud83d end"')})
    b.settimeout(2)
    assert b"bad" in (bytes(c.wbuf) or b.recv(4096))
    a.close()
    b.close()


# --------------------------------------------------------------------------- v3


def _iso(t):
    import time
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + ".000Z"


def _jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def _codex_dir(home, t):
    import time
    lt = time.localtime(t)
    return home / ".codex" / "sessions" / ("%04d" % lt.tm_year) / ("%02d" % lt.tm_mon) / ("%02d" % lt.tm_mday)


def _rollout_name(t, tid):
    import time
    return "rollout-%s-%s.jsonl" % (time.strftime("%Y-%m-%dT%H-%M-%S", time.localtime(t)), tid)


def _codex_meta(tid, cwd, t, **kw):
    return {"timestamp": _iso(t), "type": "session_meta",
            "payload": dict({"id": tid, "cwd": cwd, "timestamp": _iso(t), "source": "cli"}, **kw)}


def _user_item(text, t):
    return {"timestamp": _iso(t), "type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "UserMessage", "content": [{"type": "text", "text": text}]}}}


def test_history_lists_claude_and_codex(tmp_path, monkeypatch):
    monkeypatch.delenv("GLIMPSE_CODEX_HOME", raising=False); monkeypatch.delenv("CODEX_HOME", raising=False)
    import time
    monkeypatch.setenv("HOME", str(tmp_path))
    A._HIST_CACHE.clear()
    t = time.time()
    proj = tmp_path / ".claude" / "projects" / "-x-proj"
    old = _jsonl(proj / "c-old.jsonl", [
        {"type": "permission-mode", "permissionMode": "default"},
        {"type": "user", "cwd": "/x/proj", "message": {"content": "<command-name>/clear</command-name>"}},
        {"type": "user", "cwd": "/x/proj", "isMeta": True, "message": {"content": "meta"}},
        {"type": "user", "cwd": "/x/proj", "message": {"content": "<system-reminder>r</system-reminder>"}},
        {"type": "user", "cwd": "/x/proj", "message": {"content": [{"type": "text", "text": "fix the bug\nplease"}]}}])
    os.utime(old, (t - 3600, t - 3600))
    _jsonl(proj / "c-new.jsonl", [{"type": "user", "cwd": "/x/proj", "message": {"content": "x" * 200}}])
    _jsonl(proj / "c-empty.jsonl", [{"type": "summary"}])                      # never prompted: skipped
    _jsonl(proj / "c-new" / "subagents" / "agent-1.jsonl", [{"type": "user", "message": {"content": "sub"}}])
    _jsonl(proj / "agent-abc.jsonl", [{"type": "user", "isSidechain": True, "message": {"content": "side"}}])
    d = _codex_dir(tmp_path, t)
    cx = _jsonl(d / _rollout_name(t - 600, "tid-1"), [_codex_meta("tid-1", "/y", t - 600),
                                                      {"type": "turn_context", "payload": {"model": "m"}},
                                                      _user_item("codex task", t - 590)])
    os.utime(cx, (t - 600, t - 600))
    _jsonl(d / _rollout_name(t - 500, "tid-sub"), [
        _codex_meta("tid-sub", "/y", t - 500, source={"subagent": {}}, thread_source="subagent"),
        _user_item("sub task", t - 500)])
    items = A.list_history(None, 30)
    assert [(i["kind"], i["id"]) for i in items] == [("claude", "c-new"), ("codex", "tid-1"), ("claude", "c-old")]
    assert items[0]["active"] and not items[1]["active"]
    assert len(items[0]["title"]) == 80
    assert items[2]["title"] == "fix the bug please" and items[2]["cwd"] == "/x/proj"
    assert items[1]["cwd"] == "/y" and items[1]["title"] == "codex task"
    assert [i["id"] for i in A.list_history("codex", 30)] == ["tid-1"]
    assert [i["id"] for i in A.list_history(None, 30, owned=["c-new"])] == ["tid-1", "c-old"]
    assert len(A.list_history(None, 1)) == 1


def test_usage_today_incremental(tmp_path, monkeypatch):
    monkeypatch.delenv("GLIMPSE_CODEX_HOME", raising=False); monkeypatch.delenv("CODEX_HOME", raising=False)
    import time
    monkeypatch.setenv("HOME", str(tmp_path))
    t = time.time()
    d0 = A.day_start(t)
    now_ = max(d0 + 60, t - 60)
    yday = d0 - 3600

    def asst(mid, ts, i, o, cr=0, cw=0, model="opus"):
        return {"type": "assistant", "timestamp": _iso(ts), "message": {"id": mid, "model": model, "usage": {
            "input_tokens": i, "output_tokens": o, "cache_read_input_tokens": cr, "cache_creation_input_tokens": cw}}}
    cf = _jsonl(tmp_path / ".claude" / "projects" / "p" / "a.jsonl", [
        asst("m0", yday, 1000, 1000),                       # yesterday: ignored
        asst("m1", now_, 10, 5, 100, 20), asst("m1", now_, 10, 5, 100, 20),   # same message twice
        asst("m2", now_, 1, 2)])
    # the same message in a fork / sidechain file is counted once
    _jsonl(tmp_path / ".claude" / "projects" / "p" / "a" / "subagents" / "agent-x.jsonl", [asst("m2", now_, 1, 2)])

    def tc(ts, inp, cached, out):
        return {"timestamp": _iso(ts), "type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out}}}}
    xf = _jsonl(_codex_dir(tmp_path, t) / _rollout_name(t, "tid"), [
        _codex_meta("tid", "/y", yday), {"type": "turn_context", "payload": {"model": "gpt-x"}},
        tc(yday, 1000, 400, 100),                           # total before today
        tc(now_, 1500, 600, 150), tc(now_, 2000, 900, 300)])  # last total today
    u = A.UsageToday()
    r = u.scan(t)
    assert r["day"] == time.strftime("%Y-%m-%d", time.localtime(t))
    assert r["claude"] == {"input": 11, "output": 7, "cache_read": 100, "cache_write": 20}
    assert r["codex"] == {"input": 500, "output": 200, "cache_read": 500}
    assert r["by_model"]["opus"] == {"input": 131, "output": 7} and r["by_model"]["gpt-x"] == {"input": 1000, "output": 200}
    # incremental: appended lines are read from the saved offset, nothing is double counted
    pos = u.files[str(cf)]["pos"]
    with open(cf, "a") as f:
        f.write(json.dumps(asst("m3", now_, 100, 50)) + "\n" + '{"partial')
    with open(xf, "a") as f:
        f.write(json.dumps(tc(now_, 3000, 900, 400)) + "\n")
    r = u.scan(t)
    assert u.files[str(cf)]["pos"] > pos
    assert r["claude"]["input"] == 111 and r["claude"]["output"] == 57
    assert r["codex"] == {"input": 1500, "output": 300, "cache_read": 500}
    assert u.scan(t) == r                                   # unchanged files: same result
    # the next day starts from zero
    assert u.scan(d0 + 86400 + 7200)["claude"]["input"] == 0


def test_terminal_reports_are_not_user_input():
    assert not A.is_user_keys(b"\x1b[I")
    assert not A.is_user_keys(b"\x1b[O\x1b[I")
    assert not A.is_user_keys(b"\x1b[<0;12;5M\x1b[<0;12;5m")
    assert not A.is_user_keys(b"\x1b[12;40R")
    assert not A.is_user_keys(b"abc")
    assert A.is_user_keys(b"\r")
    assert A.is_user_keys(b"\x1b")
    assert A.is_user_keys(b"\x1b[A")
    assert A.is_user_keys(b"\x1b[Ix\r")
    assert A.is_user_keys(b"\x03")


def test_focus_report_keeps_pending():
    d = A.Daemon.__new__(A.Daemon)
    _, s = _session()
    s.on_hook(dict(PERM_EV), "w1")
    s.fd = None
    d.sessions = {"s1": s}
    d.send = lambda c, obj: None
    c = A.Client(None)
    c.kind = "hub"
    A.Daemon.handle(d, c, {"op": "in", "sid": "s1", "d": A.b64e(b"\x1b[I")})
    assert s.pending is not None
    A.Daemon.handle(d, c, {"op": "in", "sid": "s1", "d": A.b64e(b"\r")})
    assert s.pending is None


def test_rollout_matching_requires_start_after_spawn(tmp_path, monkeypatch):
    monkeypatch.delenv("GLIMPSE_CODEX_HOME", raising=False); monkeypatch.delenv("CODEX_HOME", raising=False)
    import time
    monkeypatch.setenv("HOME", str(tmp_path))
    t = time.time()
    d = _codex_dir(tmp_path, t)
    cwd = str(tmp_path)
    # an older conversation in the same cwd that is still being written (mtime is fresh)
    _jsonl(d / _rollout_name(t - 3600, "old"), [_codex_meta("old", cwd, t - 3600)])
    assert A.find_codex_rollout(cwd, t, set()) is None
    new = _jsonl(d / _rollout_name(t + 1, "new"), [_codex_meta("new", cwd, t + 1)])
    _jsonl(d / _rollout_name(t + 1, "other"), [_codex_meta("other", "/elsewhere", t + 1)])
    assert A.find_codex_rollout(cwd, t, set()) == str(new)
    assert A.find_codex_rollout(cwd, t, {str(new)}) is None
    # no payload timestamp: the file name is used
    nots = _jsonl(d / _rollout_name(t + 2, "nots"), [{"type": "session_meta", "payload": {"id": "nots", "cwd": cwd}}])
    assert A.find_codex_rollout(cwd, t, {str(new)}) == str(nots)
    # resumed conversations are found by id, any date
    od = tmp_path / ".codex" / "sessions" / "2020" / "01" / "02"
    f = _jsonl(od / "rollout-2020-01-02T03-04-05-tid-9.jsonl", [_codex_meta("tid-9", cwd, 0)])
    assert A.find_codex_rollout_by_id("tid-9") == str(f)
    assert A.find_codex_rollout_by_id("*") is None and A.find_codex_rollout_by_id("nope") is None
    # the session index names the day, so the lookup does not have to scan the whole home
    idx = tmp_path / ".codex" / "session_index.jsonl"
    idx.write_text('{"id": "indexed", "updated_at": "2020-01-02T03:04:05.000000Z"}\n')
    g = _jsonl(od / "rollout-2020-01-02T03-04-05-indexed.jsonl", [_codex_meta("indexed", cwd, 0)])
    assert A.find_codex_rollout_by_id("indexed") == str(g)
    # a conversation resumed on a later day outgrows the index: the newer file wins
    later = tmp_path / ".codex" / "sessions" / "2020" / "02" / "01"
    h = _jsonl(later / "rollout-2020-02-01T00-00-00-indexed.jsonl", [_codex_meta("indexed", cwd, 0)])
    os.utime(str(g), (t - 5000, t - 5000))
    os.utime(str(h), (t, t))
    assert A.find_codex_rollout_by_id("indexed") == str(h)
    import calendar
    assert A.iso_ts("2026-10-06T12:53:28.5Z") == calendar.timegm((2026, 10, 6, 12, 53, 28)) + 0.5


class SubsDaemon(FakeDaemon):
    def __init__(self):
        FakeDaemon.__init__(self)
        self.subs_sent = []
        self.events = []

    def send_subs(self, s, obj):
        self.subs_sent.append(obj)

    def broadcast(self, obj):
        if obj.get("t") == "event":
            self.events.append(obj)

    def taken_rollouts(self):
        return set()


def test_resumed_codex_imports_history_without_events(tmp_path):
    import time
    t = time.time()
    rows = [_codex_meta("tid", "/y", t - 900), {"type": "turn_context", "payload": {
        "model": "gpt-x", "effort": "high", "approval_policy": "on-request",
        "sandbox_policy": {"type": "workspace-write"}}}]
    for i in range(250):
        rows.append(_user_item("q%d" % i, t - 800))
    rows.append({"timestamp": _iso(t - 700), "type": "event_msg",
                 "payload": {"type": "task_complete", "last_agent_message": "old done"}})
    rows.append({"timestamp": _iso(t - 700), "type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": {"input_tokens": 50, "cached_input_tokens": 10, "output_tokens": 5}}}})
    f = _jsonl(tmp_path / "r.jsonl", rows)
    d = SubsDaemon()
    s = A.Session(d, "s1", "codex", "n", "/y", ["codex"], 80, 24)
    s.spawned_at = t
    s.attach_rollout(str(f), import_history=True)
    assert len(s.chat) == A.RESUME_IMPORT and s.chat[-1]["text"] == "old done"
    assert s.chat[-2]["text"] == "q249"
    assert d.events == [] and s.status == "starting"
    assert s.usage["input"] == 40 and s.agent_session_id == "tid"
    assert s.info()["mode"] == {"model": "gpt-x", "effort": "high", "approval": "on-request",
                                "sandbox": "workspace-write"}
    # new lines after the import are tailed (and do fire events); nothing is read twice
    with open(f, "a") as fh:
        fh.write(json.dumps(_user_item("fresh", t + 5)) + "\n")
        fh.write(json.dumps({"timestamp": _iso(t + 6), "type": "event_msg",
                             "payload": {"type": "task_complete", "last_agent_message": "new done"}}) + "\n")
    s.poll_tail()
    assert s.chat[-1]["text"] == "fresh" and len(s.chat) == A.RESUME_IMPORT + 1
    assert len(d.events) == 1 and s.status == "idle"


def test_claude_history_replay_fires_no_events(tmp_path):
    import time
    t = time.time()
    f = _jsonl(tmp_path / "c.jsonl", [
        {"type": "user", "timestamp": _iso(t - 600), "message": {"content": "old question"}},
        {"type": "assistant", "timestamp": _iso(t - 590), "message": {"content": "old answer"}}])
    d = SubsDaemon()
    s = A.Session(d, "s1", "codex", "n", "/", [], 80, 24)    # tail_kind decides the parser
    s.spawned_at = t
    s.set_transcript(str(f))
    s.poll_tail()
    assert [c["text"] for c in s.chat] == ["old question", "old answer"] and d.events == []
    # old codex-style "@done" lines are skipped too
    s2 = A.Session(d, "s2", "codex", "n", "/", [], 80, 24)
    s2.spawned_at = t
    s2.tail_kind = "codex"
    s2.tail = A.Tail(str(_jsonl(tmp_path / "x.jsonl", [
        {"timestamp": _iso(t - 60), "type": "event_msg", "payload": {"type": "task_complete", "error": {"message": "x"}}}])))
    s2.poll_tail()
    assert s2.status == "starting" and d.events == []


class FakeSel:
    def register(self, *a):
        pass

    def unregister(self, *a):
        pass

    def modify(self, *a):
        pass


@pytest.fixture(autouse=True)
def _own_codex_home(tmp_path, monkeypatch):
    """A test that does not set up its own HOME must never reach the real codex homes: the conversation store is
    an empty dir under tmp_path, Glimpse's config home another."""
    monkeypatch.setenv("GLIMPSE_CODEX_HOME", str(tmp_path / "glimpse-codex-home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-official-codex"))


def _daemon(tmp_path):
    d = A.Daemon("x.sock", str(tmp_path))
    d.sel = FakeSel()
    d.out = []
    d.broadcast = lambda obj: d.out.append(obj)
    return d


def _drain(d):
    """run worker-thread results the way tick() does (the stubbed workers below run inline)"""
    while d.bg_done:
        cb, res, err = d.bg_done.pop(0)
        cb(res, err)


def test_netinfo_and_speedtest_ops(tmp_path, monkeypatch):
    d = _daemon(tmp_path)
    d.background = lambda fn: fn()
    sent = []
    d.send = lambda c, obj: sent.append(obj)
    looks = []
    monkeypatch.setattr(A, "fetch_netinfo", lambda: looks.append(1) or {"ip": "203.0.113.9", "city": "Shanghai"})
    d.handle(None, {"op": "netinfo", "req": 1})
    _drain(d)
    assert sent[-1]["t"] == "netinfo" and sent[-1]["req"] == 1 and sent[-1]["ip"] == "203.0.113.9" and sent[-1]["ts"]
    d.handle(None, {"op": "netinfo", "req": 2})                     # cached
    assert sent[-1]["req"] == 2 and len(looks) == 1
    d.handle(None, {"op": "netinfo", "req": 3, "refresh": True})    # refresh looks it up again
    _drain(d)
    assert sent[-1]["req"] == 3 and len(looks) == 2

    def down():
        raise OSError("no route")
    monkeypatch.setattr(A, "fetch_netinfo", down)
    d.handle(None, {"op": "netinfo", "req": 4, "refresh": True})
    _drain(d)
    assert sent[-1]["t"] == "error" and "no route" in sent[-1]["msg"]
    # speed test: one at a time; the busy flag clears on success and on failure
    monkeypatch.setattr(A, "speed_test", lambda: {"down_bps": 1000, "bytes": 10, "secs": 1.0, "ttfb_ms": 5.0})
    d.background = lambda fn: None                                   # keep it running
    d.handle(None, {"op": "speedtest", "req": 5})
    d.handle(None, {"op": "speedtest", "req": 6})
    assert sent[-1]["t"] == "error" and sent[-1]["req"] == 6
    d._speed_busy = False
    d.background = lambda fn: fn()
    d.handle(None, {"op": "speedtest", "req": 7})
    _drain(d)
    assert sent[-1] == {"t": "speedtest", "req": 7, "down_bps": 1000, "bytes": 10, "secs": 1.0, "ttfb_ms": 5.0}

    def slow():
        raise TimeoutError("timed out")
    monkeypatch.setattr(A, "speed_test", slow)
    d.handle(None, {"op": "speedtest", "req": 8})
    _drain(d)
    assert sent[-1]["t"] == "error" and "timed out" in sent[-1]["msg"] and not d._speed_busy


def test_speed_test_measures_download(monkeypatch):
    import io
    import urllib.request

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    seen = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout: seen.append(req.full_url) or Resp(b"x" * 3000))
    r = A.speed_test(nbytes=3000, timeout=5)
    assert seen == [A.SPEED_URL % 3000] and r["bytes"] == 3000 and r["down_bps"] > 0 and r["ttfb_ms"] >= 0
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout: Resp(json.dumps(
        {"ip": "198.51.100.7", "city": "Hangzhou", "region": "Zhejiang", "country": "CN", "org": "AS1", "extra": 1}).encode()))
    assert A.fetch_netinfo() == {"ip": "198.51.100.7", "city": "Hangzhou", "region": "Zhejiang", "country": "CN",
                                 "org": "AS1", "timezone": ""}
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout: Resp(b'{"bogon": true}'))
    import pytest
    with pytest.raises(RuntimeError):
        A.fetch_netinfo()


ASK3 = {"hook_event_name": "PreToolUse", "session_id": "abc", "tool_name": "AskUserQuestion", "tool_input": {"questions": [
    {"question": "文件功能的范围？", "header": "范围", "multiSelect": False,
     "options": [{"label": "只读浏览 + 改动列表 (Recommended)", "description": "目录树、文件预览"}, {"label": "只读浏览"}]},
    {"question": "电脑宽屏上怎么摆？", "header": "桌面布局", "options": [{"label": "宽屏左右并排"}, {"label": "都用标签切换"}]},
    {"question": "敏感文件（.env、私钥等）怎么处理？", "header": "敏感文件", "options": [{"label": "列出，点“显示”才读"}]}]}}
# screens as claude draws its multi-question picker (taken from a real session, trimmed)
SCR_Q2 = ["❯ 我想和对话还有终端并列搞一个文件预览目录，可行吗？", "─" * 60,
          "←  ☒ 范围  ☐ 桌面布局  ☐ 敏感文件  ✔ Submit  →", "", "电脑宽屏上怎么摆？", "",
          "❯ 1. 宽屏左右并排", "  2. 都用标签切换", "", "Enter to select · Tab/Arrow keys to navigate · Esc to cancel"]
SCR_REVIEW = ["─" * 60, "←  ☒ 范围  ☒ 桌面布局  ☒ 敏感文件  ✔ Submit  →", "", "Review your answers", "",
              " ● 文件功能的范围？", "   → 只读浏览 + 改动列表 (Recommended)", " ● 电脑宽屏上怎么摆？", "   → 宽屏左右并排", "",
              "Ready to submit your answers?", "", "❯ 1. Submit answers", "  2. Cancel", "",
              "Enter to select · Tab/Arrow keys to navigate · Esc to cancel"]


def test_ask_user_question_keeps_every_question_and_follows_the_picker():
    d, s = _session()
    s.on_hook(dict(ASK3))
    q = s.question
    assert q["qi"] == 0 and len(q["questions"]) == 3 and q["answered"] == [False] * 3 and not q["review"]
    assert q["question"] == "文件功能的范围？" and q["options"][0]["label"].startswith("只读浏览")   # = question 1
    assert "(+2 个问题)" in s.detail
    items = q["questions"]
    p = A.question_progress(SCR_Q2, items)
    assert p == {"qi": 1, "answered": [True, False, False], "review": False}
    r = A.question_progress(SCR_REVIEW, items)
    assert r["review"] and r["answered"] == [True] * 3 and r["submit"][0] == {"n": 1, "label": "Submit answers"}
    assert [x["a"] for x in r["summary"]] == ["只读浏览 + 改动列表 (Recommended)", "宽屏左右并排", ""]
    assert A.question_progress(["no picker here", "❯ 1. x"], items) is None
    # a question whose text is not on the screen: the first unanswered one
    odd = SCR_Q2[:4] + ["(garbled)"] + SCR_Q2[5:]
    assert A.question_progress(odd, items)["qi"] == 1

    # check_menu() follows the screen: top-level fields become question 2, then the submit page
    class Scr:
        def __init__(self, lines):
            self.l = lines

        def lines(self):
            return self.l

        def menu(self):
            return A.parse_menu(self.l)
    s.screen = Scr(SCR_Q2)
    s.menu_dirty, s.activity = True, 0
    s.check_menu(100)
    assert s.question["qi"] == 1 and s.question["question"] == "电脑宽屏上怎么摆？" and s.question["header"] == "桌面布局"
    s.screen = Scr(SCR_REVIEW)
    s.menu_dirty = True
    s.check_menu(200)
    assert s.question["review"] and s.question["submit"] and len(s.question["summary"]) == 3
    # answered (PostToolUse) clears it; a single question stays the old flat shape
    s.on_hook({"hook_event_name": "PostToolUse", "tool_name": "AskUserQuestion", "tool_input": ASK3["tool_input"]})
    assert s.question is None
    one = dict(ASK3, tool_input={"questions": ASK3["tool_input"]["questions"][:1]})
    s.on_hook(one)
    assert "questions" not in s.question and s.question["question"] == "文件功能的范围？"


def test_fs_list_read_confined_to_the_session_dir(tmp_path):
    import pytest
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "node_modules").mkdir()
    (root / "src" / "a.py").write_text("print('hi')\n")
    (root / "README.md").write_text("# T\n")
    (root / ".env").write_text("TOKEN=x\n")
    (root / ".env.example").write_text("TOKEN=\n")
    (root / "cfg.json").write_text('{"k": "sk-ant-' + "a" * 30 + '"}')
    (root / "gbk.txt").write_bytes("中文内容".encode("gb18030"))
    (root / "bin.dat").write_bytes(b"\x00\x01\x02" * 10)
    (root / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 20)
    (root / "big.txt").write_text("x" * (A.FS_TEXT_MAX + 10))
    (tmp_path / "outside.txt").write_text("secret")
    (root / "link_out").symlink_to(tmp_path / "outside.txt")
    (root / "link_in").symlink_to(root / "README.md")
    ls = A.fs_list(str(root), "")
    names = [e["name"] for e in ls["entries"]]
    assert ".git" not in names and names[:2] == ["node_modules", "src"]               # dirs first, .git hidden
    by = {e["name"]: e for e in ls["entries"]}
    assert by["node_modules"].get("dim") and by[".env"].get("sensitive") and not by[".env.example"].get("sensitive")
    assert by["link_out"].get("out") and not by["link_in"].get("out")
    assert A.fs_list(str(root), "src")["entries"][0]["name"] == "a.py"
    # nothing outside the session directory: .., absolute-looking paths, symlinks out
    for bad in ("../outside.txt", "src/../../outside.txt", "link_out"):
        with pytest.raises(ValueError):
            A.fs_read(str(root), bad)
    assert A.fs_read(str(root), "/README.md")["text"] == "# T\n"                       # "/" = the session root
    assert A.fs_read(str(root), "link_in")["text"] == "# T\n"
    assert A.fs_read(str(root), "src/a.py")["kind"] == "text"
    assert A.fs_read(str(root), ".env")["kind"] == "sensitive" and "text" not in A.fs_read(str(root), ".env")
    assert A.fs_read(str(root), ".env", force=True)["text"] == "TOKEN=x\n"
    assert A.fs_read(str(root), "cfg.json") == dict(A.fs_read(str(root), "cfg.json"), kind="sensitive", reason="content")
    g = A.fs_read(str(root), "gbk.txt")
    assert g["text"] == "中文内容" and g["encoding"] == "gb18030"
    assert A.fs_read(str(root), "bin.dat")["kind"] == "binary"
    im = A.fs_read(str(root), "pic.png")
    assert im["kind"] == "image" and im["mime"] == "image/png" and base64.b64decode(im["data"]).startswith(b"\x89PNG")
    big = A.fs_read(str(root), "big.txt")
    assert big["truncated"] and len(big["text"]) == A.FS_TEXT_MAX
    with pytest.raises(ValueError):
        A.fs_read(str(root), "src")                                                    # a directory


def test_fs_gates_glimpse_secrets_and_keys_in_content(tmp_path, monkeypatch):
    # a session in the Glimpse checkout itself: data/ (token, auth, VAPID, memory) and config.json are gated
    root = tmp_path / "glimpse"
    (root / "data" / "agent").mkdir(parents=True)
    (root / "data" / "token").write_text("plain-token-value")
    (root / "data" / "agent" / "sessions.json").write_text("{}")
    (root / "config.json").write_text('{"keys": {"profiles": [{"name": "k", "value": "abc"}]}}')
    (root / "notes.txt").write_text("hello")
    monkeypatch.setenv("GLIMPSE_CONFIG", str(root / "config.json"))
    monkeypatch.setattr(A, "FS_PRIVATE", A.fs_private_paths(str(root / "data" / "agent")))
    for p in ("data/token", "data/agent/sessions.json", "config.json"):
        assert A.fs_read(str(root), p)["kind"] == "sensitive", p
    assert A.fs_read(str(root), "notes.txt")["kind"] == "text"
    assert {e["name"]: e.get("sensitive") for e in A.fs_list(str(root), "")["entries"]}["config.json"]
    assert A.fs_read(str(root), "config.json", force=True)["kind"] == "text"
    # a long value assigned to a key / token / password field, in any file
    (root / "app.yml").write_text("db:\n  password: 'Xk29fhQ0aLm3PzR8tY5uW1vB'\n")
    (root / "ok.yml").write_text("token_ttl: 3600\nname: some-really-long-but-ordinary-name\n")
    assert A.fs_read(str(root), "app.yml") == dict(A.fs_read(str(root), "app.yml"), kind="sensitive", reason="content")
    assert A.fs_read(str(root), "ok.yml")["kind"] == "text"


def test_fs_git_status_and_diff(tmp_path):
    import subprocess
    root = tmp_path / "repo"
    (root / "sub").mkdir(parents=True)
    git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=root, check=True,
                                    capture_output=True)
    assert A.fs_git(str(root)) == {"repo": False, "files": []}
    git("init", "-q")
    (root / "a.txt").write_text("one\ntwo\n")
    (root / "sub" / "b.txt").write_text("b\n")
    (root / ".env").write_text("K=1\n")
    git("add", "a.txt", "sub/b.txt", ".env")
    git("commit", "-qm", "init")
    (root / "a.txt").write_text("one\nTWO\nthree\n")
    (root / "new.txt").write_text("fresh\n")
    (root / "sub" / "b.txt").unlink()
    (root / ".env").write_text("K=2\n")
    st = A.fs_git(str(root))
    files = {f["path"]: f for f in st["files"]}
    assert st["repo"] and st["branch"] in ("master", "main")
    assert files["a.txt"]["st"] == "M" and files["a.txt"]["add"] == 2 and files["a.txt"]["del"] == 1
    assert files["new.txt"]["st"] == "U" and files["sub/b.txt"]["st"] == "D"
    d = A.fs_diff(str(root), "a.txt")
    assert d["kind"] == "diff" and "+TWO" in d["text"] and "-two" in d["text"]
    u = A.fs_diff(str(root), "new.txt")
    assert u["kind"] == "diff" and "+fresh" in u["text"]
    assert A.fs_diff(str(root), ".env")["kind"] == "sensitive" and "+K=2" in A.fs_diff(str(root), ".env", force=True)["text"]
    # a session started in a sub directory only sees changes below it, with paths relative to it
    assert [f["path"] for f in A.fs_git(str(root / "sub"))["files"]] == ["b.txt"]


def test_fs_write_create_mkdir(tmp_path, monkeypatch):
    import pytest
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]\n")
    (root / "src" / "a.py").write_text("x = 1\n")
    (root / "win.txt").write_bytes(b"a\r\nb\r\n")
    (root / "gbk.txt").write_bytes("旧内容".encode("gb18030"))
    (tmp_path / "outside.txt").write_text("o")
    (root / "out_link").symlink_to(tmp_path / "outside.txt")
    (root / "in_link").symlink_to(root / "src" / "a.py")
    os.chmod(root / "src" / "a.py", 0o640)
    monkeypatch.setattr(A, "FS_PRIVATE", {str(root / "data")})
    (root / "data").mkdir()
    (root / "data" / "token").write_text("t")
    r = A.fs_read(str(root), "src/a.py")
    assert r["editable"] and r["sig"] == A.fs_sig(b"x = 1\n")
    # a save from the version that is on disk
    w = A.fs_write(str(root), "src/a.py", "x = 2\n", r["sig"])
    assert w["saved"] and (root / "src" / "a.py").read_text() == "x = 2\n" and w["sig"] == A.fs_sig(b"x = 2\n")
    assert oct(os.stat(root / "src" / "a.py").st_mode & 0o777) == "0o640"                 # mode kept
    # the file changed meanwhile (the AI edited it): refused unless forced
    (root / "src" / "a.py").write_text("x = 3  # by the AI\n")
    c = A.fs_write(str(root), "src/a.py", "x = 4\n", w["sig"])
    assert c == {"conflict": True, "sig": A.fs_sig(b"x = 3  # by the AI\n")} and "AI" in (root / "src" / "a.py").read_text()
    assert A.fs_write(str(root), "src/a.py", "x = 4\n", w["sig"], force=True)["saved"]
    # CRLF and gb18030 files keep their line ends / encoding
    rw = A.fs_read(str(root), "win.txt")
    A.fs_write(str(root), "win.txt", rw["text"].replace("\r\n", "\n") + "c\n", rw["sig"])
    assert (root / "win.txt").read_bytes() == b"a\r\nb\r\nc\r\n"
    rg = A.fs_read(str(root), "gbk.txt")
    A.fs_write(str(root), "gbk.txt", "新内容", rg["sig"])
    assert (root / "gbk.txt").read_bytes() == "新内容".encode("gb18030")
    # a symlink inside: the target is written, the link stays
    ri = A.fs_read(str(root), "in_link")
    A.fs_write(str(root), "in_link", "y = 1\n", ri["sig"])
    assert (root / "in_link").is_symlink() and (root / "src" / "a.py").read_text() == "y = 1\n"
    # never outside, never Glimpse's data, never .git
    for bad in ("../outside.txt", "out_link", "data/token", ".git/config"):
        with pytest.raises(ValueError):
            A.fs_write(str(root), bad, "x", "0" * 16, force=True)
    assert (tmp_path / "outside.txt").read_text() == "o" and (root / "data" / "token").read_text() == "t"
    assert not A.fs_read(str(root), ".git/config")["editable"]
    # new files / folders
    assert A.fs_create(str(root), "docs/new/notes.md", "# hi\n") == {"created": "docs/new/notes.md", "dir": False, "sig": A.fs_sig(b"# hi\n")}
    assert (root / "docs" / "new" / "notes.md").read_text() == "# hi\n"
    assert A.fs_mkdir(str(root), "lib") == {"created": "lib", "dir": True} and (root / "lib").is_dir()
    for bad in ("src/a.py", "lib", "", "/", "..", "a/../../x", "../x", "out_link/x", ".git/hooks/x", "data/x", "a\nb", "a\\b"):
        with pytest.raises(ValueError):
            A.fs_create(str(root), bad, "x")
    with pytest.raises(ValueError):
        A.fs_mkdir(str(root), "src")
    assert not (tmp_path / "x").exists()


def test_fs_op_replies_in_place(tmp_path):
    (tmp_path / "state").mkdir()
    d = _daemon(tmp_path / "state")
    d.background = lambda fn: fn()
    sent = []
    d.send = lambda c, obj: sent.append(obj)

    proj = tmp_path / "proj"                   # the session's directory, next to (not inside) the daemon's state dir
    proj.mkdir()

    class S:
        sid, cwd = "s9", str(proj)
    (proj / "x.txt").write_text("hello")
    d.fs_op(None, 3, S, "read", "x.txt", False)
    assert sent[-1]["t"] == "fs" and sent[-1]["req"] == 3 and sent[-1]["text"] == "hello" and sent[-1]["action"] == "read"
    d.fs_op(None, 4, S, "read", "../etc/passwd", False)
    assert sent[-1]["error"] == "路径不在会话目录内" and sent[-1]["path"] == "../etc/passwd"
    d.fs_op(None, 5, S, "list", "nope", False)
    assert sent[-1]["error"] and sent[-1]["action"] == "list"
    d.fs_op(None, 6, S, "git", "", False)
    while d.bg_done:
        cb, res, err = d.bg_done.pop(0)
        cb(res, err)
    assert sent[-1]["action"] == "git" and sent[-1]["repo"] is False


def test_upgrade_daemon_replaces_only_outdated_idle_daemons(monkeypatch):
    killed, alive = [], [True]
    monkeypatch.setattr(A, "CODE_ID", "new")
    monkeypatch.setattr(A, "daemon_addr", lambda: ("x.sock", None))
    monkeypatch.setattr(A.os, "kill", lambda pid, sig: killed.append((pid, sig)) or alive.__setitem__(0, False))

    class S:
        def close(self):
            pass

    def conn(addr, timeout=None):
        if alive[0]:
            return S()
        raise OSError("gone")
    monkeypatch.setattr(A, "connect", conn)
    live = {"sid": "a", "pid": 7, "exit_code": None, "status": "idle"}
    done = {"sid": "b", "pid": 8, "exit_code": 0, "status": "exited"}

    def hello(code, sessions):
        monkeypatch.setattr(A, "daemon_hello", lambda addr: {"t": "hello", "code": code, "pid": 4242, "sessions": sessions})
        alive[0] = True
    hello("new", [])
    assert A.upgrade_daemon() is None and killed == []                      # current code
    hello(None, [live])                                                      # old daemon without a code id
    assert A.upgrade_daemon() == "outdated" and killed == []                # sessions running: kept
    hello("old", [done])
    assert A.upgrade_daemon() == "replaced" and killed == [(4242, A.signal.SIGTERM)]
    killed.clear()
    hello("old", [live])
    assert A.upgrade_daemon(force=True) == "replaced" and killed == [(4242, A.signal.SIGTERM)]
    killed.clear()
    monkeypatch.setattr(A, "daemon_hello", lambda addr: None)               # no daemon yet
    assert A.upgrade_daemon() is None
    monkeypatch.setattr(A, "CODE_ID", "")                                    # unknown own code: never replace
    hello("old", [])
    assert A.upgrade_daemon() is None and killed == []
    # the hello reply carries the code id
    assert A.code_id(b"abc") == A.hashlib.sha256(b"abc").hexdigest()[:12]


def test_hello_reports_code_id(tmp_path):
    d = _daemon(tmp_path)
    sent = []
    d.send = lambda c, obj: sent.append(obj)

    class C:
        kind = None
    d.handle(C(), {"op": "hello", "client": "probe"})
    assert sent[-1]["t"] == "hello" and sent[-1]["code"] == A.CODE_ID and len(A.CODE_ID) == 12


def test_gemini_preset_argv_is_not_prefixed(tmp_path, monkeypatch):
    d = _daemon(tmp_path)
    monkeypatch.setattr(A.Session, "spawn", lambda self, resume=False: setattr(self, "fd", 99) or
                        setattr(self, "pid", 4242))
    assert d.create("gemini", str(tmp_path), None, ["agy"], 80, 24).argv == ["agy"]
    assert d.create("gemini", str(tmp_path), None, ["agy", "--mode", "auto"], 80, 24).argv == \
        ["agy", "--mode", "auto"]
    assert d.create("gemini", str(tmp_path), None, ["--mode", "auto"], 80, 24).argv == \
        ["agy", "--mode", "auto"]


def test_delete_sequencing(tmp_path, monkeypatch):
    d = _daemon(tmp_path)
    monkeypatch.setattr(A.Session, "spawn", lambda self, resume=False: setattr(self, "fd", 99) or
                        setattr(self, "pid", 4242))
    killed = []
    monkeypatch.setattr(A.Daemon, "kill", lambda self, s: killed.append(s.sid) or setattr(s, "killed", True))
    s = d.create("shell", str(tmp_path), None, None, 80, 24)
    sent = []
    d.send = lambda c, obj: sent.append(obj)
    d.handle(None, {"op": "delete", "sid": s.sid, "req": 7})
    assert killed == [s.sid] and s.sid in d.sessions and sent == []    # waits for the exit
    s.fd = None
    s.on_exit(-15)
    assert s.sid not in d.sessions and {"t": "gone", "sid": s.sid} in d.out
    assert sent == [{"t": "ok", "req": 7, "sid": s.sid}]
    assert not [o for o in d.out if o.get("t") == "event"]         # no "exited" push for a deleted session
    # exited sessions are deleted right away
    s2 = d.create("shell", str(tmp_path), None, None, 80, 24)
    s2.fd = None
    d.handle(None, {"op": "delete", "sid": s2.sid, "req": 8})
    assert s2.sid not in d.sessions and sent[-1] == {"t": "ok", "req": 8, "sid": s2.sid}


def test_create_with_resume_id(tmp_path, monkeypatch):
    d = _daemon(tmp_path)
    seen = []
    monkeypatch.setattr(A.Session, "spawn", lambda self, resume=False: seen.append((resume, self.agent_session_id))
                        or setattr(self, "fd", 99))
    s = d.create("claude", str(tmp_path), None, None, 80, 24, resume_id="abc-123")
    assert seen == [(True, "abc-123")] and s.info()["agent_session_id"] == "abc-123"
    import pytest
    with pytest.raises(RuntimeError):
        d.create("claude", str(tmp_path), None, None, 80, 24, resume_id="abc-123")   # already running
    with pytest.raises(RuntimeError):
        d.create("claude", str(tmp_path), None, None, 80, 24, resume_id="--evil")
    with pytest.raises(RuntimeError):
        d.create("shell", str(tmp_path), None, None, 80, 24, resume_id="x")


def test_first_prompt_only_on_first_spawn(tmp_path, monkeypatch):
    """A scheduled task's message goes on argv ("--", prompt last) at the first spawn only: a restart / resume
    must not send it again."""
    d = _daemon(tmp_path)
    got = []

    class Stop(Exception):
        pass

    def fork():
        raise Stop
    monkeypatch.setattr(A.pty, "fork", fork)
    monkeypatch.setattr(A.Session, "hot_key_setup", lambda self, argv: got.append(list(argv)) or None)
    with pytest.raises(Stop):
        d.create("codex", str(tmp_path), None, None, 80, 24, first_prompt="-整理今天的论文")
    assert got[-1][-2:] == ["--", "-整理今天的论文"] and got[-1][0] == "codex"
    s = next(iter(d.sessions.values()), None) or A.Session(d, "abc123", "codex", "x", str(tmp_path), ["codex"], 80, 24)
    s.first_prompt = None
    with pytest.raises(Stop):
        s.spawn(resume=False)                                     # a restart: no prompt again
    assert "--" not in got[-1]
    s2 = A.Session(d, "abc124", "claude", "x", str(tmp_path), ["claude"], 80, 24)
    s2.first_prompt, s2.agent_session_id = "go", "sid-1"
    with pytest.raises(Stop):
        s2.spawn(resume=True)                                     # resuming a conversation: never
    assert "go" not in got[-1] and s2.first_prompt is None
    for bad in ("x" * 20001, "a\x00b"):
        with pytest.raises(RuntimeError):
            d.create("claude", str(tmp_path), None, None, 80, 24, first_prompt=bad)
    with pytest.raises(Stop):
        d.create("shell", str(tmp_path), None, None, 80, 24, first_prompt="ls")   # shells: ignored
    assert "ls" not in got[-1]


def test_info_hides_argv():
    _, s = _session()
    s.argv = ["/opt/bin/claude", "--settings", "/secret/path.json"]
    info = s.info()
    assert "argv" not in info and info["argv0"] == "claude"
    assert info["mode"]["mode"] == "default" and info["overrides"] == {} and info["pending_count"] == 0


def test_codex_launch_argv_no_forced_no_daemon_and_overrides():
    _, s = _session("codex")
    s.argv = ["codex", "-m", "old"]
    assert "--no-daemon" not in s.launch_argv()                # B1: preset decides
    s.agent_session_id = "tid-1"
    s.overrides = {"model": "gpt-x"}
    argv = s.launch_argv(resume=True)
    # `resume ID` last: codex drops the -c flags before the subcommand when one follows it (key-file provider lost)
    assert argv[0] == "codex" and argv[-2:] == ["resume", "tid-1"] and argv[-4:-2] == ["-m", "gpt-x"]
    assert "old" not in argv and "tui.notifications=true" in argv
    s.overrides = {"model": "gpt-x", "effort": "max", "sandbox": "danger-full-access"}
    argv = s.launch_argv(resume=True)
    assert argv[-2:] == ["resume", "tid-1"] and argv.index("resume") > max(i for i, a in enumerate(argv) if a == "-c")
    out = A.codex_override_argv(["codex", "-m", "old", "-c", 'model_reasoning_effort="low"', "--sandbox=read-only",
                                 "--no-daemon"], {"model": "gpt-x", "effort": "high", "sandbox": "danger-full-access",
                                                  "approval": "never"})
    assert out == ["codex", "--no-daemon", "-m", "gpt-x", "-c", 'model_reasoning_effort="high"', "-a", "never",
                   "-s", "danger-full-access"]


def test_always_allow_uses_the_resolved_requests_rules():
    d, s = _session()
    s.on_hook(dict(PERM_EV, tool_name="Write", tool_input={"file_path": "/a"}, permission_suggestions=[]), "w1")
    s.on_hook(dict(PERM_EV), "w2")                      # second, different request with suggestions
    second = [p for p in s.pendings.values() if p["waiter"] == "w2"][0]
    assert s.resolve_pending("always", pid=second["id"])
    out = [o for c, o in d.sent if c == "w2"][-1]["out"]
    assert out["hookSpecificOutput"]["decision"]["updatedPermissions"][0]["rules"][0]["toolName"] == "Bash"


# --------------------------------------------------------------------------- v4

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def _screen_menu(name):
    scr = A.Screen(100, 30)
    with open(os.path.join(FIX, name), "rb") as f:
        scr.feed(f.read())
    return scr.menu()


def test_menu_claude_model_capture():
    m = _screen_menu("tui_claude_model.bin")
    assert m["kind"] == "list" and m["title"] == "Select model" and m["cursor"] == 0
    assert [o["label"] for o in m["options"]] == ["Default (recommended)", "global.anthropic.claude-opus-5-5",
                                                  "Sonnet 5", "Haiku 4.5"]
    assert m["options"][0]["current"] and not m["options"][1]["current"]
    assert m["options"][0]["desc"].endswith("(currently global.anthropic.claude-opus-5-5[1m])")   # wrapped line
    assert m["options"][3]["desc"] == "Custom Haiku model (global.anthropic.claude-haiku-4-5-20251001-v1:0)"
    assert "s to use this session only" in m["hint"]
    json.dumps(m)


def test_menu_claude_effort_slider_capture():
    m = _screen_menu("tui_claude_effort.bin")
    assert m["kind"] == "slider" and m["title"] == "Effort"
    assert [o["label"] for o in m["options"]] == ["low", "medium", "high", "xhigh", "max", "ultracode"]
    assert m["cursor"] == 2 and "Enter to confirm" in m["hint"]


def test_menu_claude_effort_slider_toggle_layout():
    """Newer layout: ultracode is a Tab toggle after "max", the slider has five stops."""
    m = _screen_menu("tui_claude_effort2.bin")
    assert m["kind"] == "slider" and m["title"] == "Effort" and m["cursor"] == 3
    assert [o["label"] for o in m["options"]] == ["low", "medium", "high", "xhigh", "max"]


def test_menu_codex_model_capture():
    m = _screen_menu("tui_codex_model.bin")
    assert m["kind"] == "list" and m["title"] == "Select Model and Effort" and m["cursor"] == 1
    assert len(m["options"]) == 8 and m["options"][1]["label"] == "GPT-6-Astra" and m["options"][1]["current"]
    assert m["options"][0]["desc"].startswith("Latest workhorse") and m["hint"] == "enter select · esc back"


def test_menu_codex_upgrade_prompt_is_a_menu():
    # Enter on this prompt runs `npm install -g @openai/codex`: it must be a menu, so that a key swap's "继续"
    # (and auto-continue) does not answer it
    m = A.parse_menu(["  ✨ Update available! 0.169.0 -> 0.171.0",
                      "  Release notes: https://github.com/openai/codex/releases/latest",
                      "",
                      "› 1. Update now (runs `npm install -g @openai/codex`)",
                      "  2. Skip",
                      "  3. Skip until next version",
                      "",
                      "  enter continue · esc skip"])
    assert m["kind"] == "list" and m["cursor"] == 0 and len(m["options"]) == 3
    assert m["options"][0]["label"].startswith("Update now") and m["options"][1]["label"] == "Skip"


def test_menu_none_without_footer_or_when_unsure():
    assert A.parse_menu(["  1. foo", "❯ 2. bar"]) is None                          # no footer
    assert A.parse_menu(["Pick", "  1. a", "  2. b", "", "Esc to cancel"]) is None   # no cursor mark
    assert A.parse_menu(["Pick", "❯ 1. a", "  3. b", "", "Esc to cancel"]) is None   # gap in numbering
    assert A.parse_menu(["", "Esc to cancel"]) is None
    many = ["Pick"] + ["%s%d. x" % ("❯ " if i == 1 else "  ", i) for i in range(1, 23)] + ["esc to cancel"]
    assert A.parse_menu(many) is None
    m = A.parse_menu(["Do you want to proceed?", "› 1. Yes", "  2. No (current)", "Esc to cancel"])
    assert m["options"][1] == {"i": 1, "label": "No", "desc": "", "current": True}
    long_ = A.parse_menu(["T", "❯ 1. " + "y" * 300, "esc to cancel"])
    assert len(long_["options"][0]["label"]) == 200


class MenuSess:
    def __init__(self, menu):
        self.fd, self.menu, self.menu_dirty, self.writes = 5, menu, False, []

    def check_menu(self, t=None):
        pass

    def touch(self):
        pass

    def user_input(self):
        pass

    def write(self, d):
        self.writes.append(d)


def _timer_daemon():
    d = A.Daemon.__new__(A.Daemon)
    d.timers = []
    return d


def _run_timers(d):
    for _, fn in sorted(d.timers, key=lambda x: x[0]):
        fn()
    d.timers = []


def test_menu_op_key_sequences():
    d = _timer_daemon()
    s = MenuSess({"kind": "list", "options": [{"i": i} for i in range(4)], "cursor": 1})
    d.menu_op(s, index=3)
    _run_timers(d)
    assert s.writes == [b"\x1b[B", b"\x1b[B", b"\r"] and s.menu is None and s.menu_dirty
    s = MenuSess({"kind": "list", "options": [{"i": i} for i in range(4)], "cursor": 2})
    d.menu_op(s, index=0)
    _run_timers(d)
    assert s.writes == [b"\x1b[A", b"\x1b[A", b"\r"]
    s = MenuSess({"kind": "slider", "options": [{"i": i} for i in range(6)], "cursor": 2})
    d.menu_op(s, index=5)
    _run_timers(d)
    assert s.writes == [b"\x1b[C"] * 3 + [b"\r"]
    s = MenuSess({"kind": "slider", "options": [{"i": i} for i in range(6)], "cursor": 2})
    d.menu_op(s, index=2)
    assert s.writes == [b"\r"]
    for key, data in (("esc", b"\x1b"), ("s", b"s")):
        s = MenuSess({"kind": "list", "options": [{"i": 0}], "cursor": 0})
        d.menu_op(s, key=key)
        assert s.writes == [data]
    import pytest
    for bad in (dict(index=4), dict(index=-1), dict(index=True), dict(key="q")):
        with pytest.raises(RuntimeError):
            d.menu_op(MenuSess({"kind": "list", "options": [{"i": i} for i in range(4)], "cursor": 0}), **bad)
    with pytest.raises(RuntimeError):
        d.menu_op(MenuSess(None), index=0)


def test_session_menu_detected_after_settle():
    _, s = _session("codex")
    with open(os.path.join(FIX, "tui_codex_model.bin"), "rb") as f:
        s.screen.feed(f.read())
    s.menu_dirty = True
    s.activity = A.now()
    s.menu_parsed = s.activity
    s.check_menu(s.activity + 0.05)
    assert s.menu is None                                    # output still settling
    s.check_menu(s.activity + 0.2)
    assert s.info()["menu"]["title"] == "Select Model and Effort"
    # output that never pauses (claude's animated logo) still gets parsed every MENU_MAX_WAIT
    s.menu, s.menu_dirty, s.menu_parsed = None, True, A.now()
    s.activity = s.menu_parsed + 0.55
    s.check_menu(s.activity + 0.01)
    assert s.menu is not None
    s.on_exit(0)
    assert s.info()["menu"] is None


def test_models_claude_from_settings(tmp_path):
    st = tmp_path / "s.json"
    st.write_text(json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": "secret-tok", "ANTHROPIC_BASE_URL": "https://x",
                                      "ANTHROPIC_DEFAULT_OPUS_MODEL": "my-opus",
                                      "ANTHROPIC_DEFAULT_HAIKU_MODEL": "my-haiku"}}))
    d = _daemon(tmp_path)
    out = []
    d.models("claude", ["claude", "--settings", str(st)], lambda r, e: out.append((r, e)))
    (r, e), = out
    assert e is None and "secret-tok" not in json.dumps(r) and "https://x" not in json.dumps(r)
    assert [m["id"] for m in r["models"]] == ["default", "opus", "sonnet", "haiku", "fable", "opusplan"]
    assert "my-opus" in r["models"][1]["desc"] and "my-haiku" in r["models"][3]["desc"]
    assert r["efforts"] == ["low", "medium", "high", "xhigh", "max", "ultracode"]
    assert r["modes"] == ["manual", "acceptEdits", "auto", "plan", "dontAsk", "bypassPermissions"]
    out = []
    d.models("claude", None, lambda r, e: out.append(r))      # no settings file: still a list
    assert out[0]["models"][0]["label"] == "Default"


CODEX_MODELS_JSON = json.dumps({"models": [
    {"slug": "b", "display_name": "B", "description": "bee", "visibility": "list", "priority": 2,
     "default_reasoning_level": "medium", "supported_reasoning_levels": [{"effort": "low"}, {"effort": "max"}]},
    {"slug": "hidden", "display_name": "H", "visibility": "hide", "priority": 0,
     "supported_reasoning_levels": [{"effort": "minimal"}]},
    {"slug": "a", "display_name": "A", "description": "ay", "visibility": "list", "priority": 1,
     "default_reasoning_level": "low",
     "supported_reasoning_levels": [{"effort": "ultra"}, {"effort": "low"}, {"effort": "xhigh"}]}]})


def test_models_codex_subprocess_and_cache(tmp_path, monkeypatch):
    d = _daemon(tmp_path)
    calls = []
    monkeypatch.setattr(A, "run_login_shell", lambda cmd, timeout, env_extra=None: calls.append(cmd) or "motd\n" + CODEX_MODELS_JSON)
    d.background = lambda fn: fn()
    out = []
    d.models("codex", ["codex", "-c", "x=1", "--no-daemon", "-p", "prof"], lambda r, e: out.append((r, e)))
    assert out == []                                          # delivered from tick() (main loop)
    d.tick()
    (r, e), = out
    assert calls == [["codex", "debug", "models", "-c", "x=1"]]
    assert [m["id"] for m in r["models"]] == ["a", "b"]
    assert r["models"][0] == {"id": "a", "label": "A", "desc": "ay", "efforts": ["ultra", "low", "xhigh"],
                              "default_effort": "low"}
    assert r["efforts"] == ["low", "xhigh", "max", "ultra"] and r["modes"] == []
    d.models("codex", ["codex", "-c", "x=1"], lambda r, e: out.append((r, e)))
    assert len(calls) == 1 and out[-1][0] is r                 # cached
    d.models_cache = {}
    monkeypatch.setattr(A, "run_login_shell", lambda cmd, timeout, env_extra=None: (_ for _ in ()).throw(RuntimeError("boom")))
    d.models("codex", None, lambda r, e: out.append((r, e)))
    d.tick()
    assert out[-1][0] is None and "boom" in out[-1][1] and d.models_cache == {}


def test_create_dedupes_resume_id(tmp_path, monkeypatch):
    d = _daemon(tmp_path)
    spawned = []

    def spawn(self, resume=False):
        spawned.append((self.sid, resume, dict(self.env)))
        self.fd, self.pid = 99, 4242
    monkeypatch.setattr(A.Session, "spawn", spawn)
    out = []
    d.create_or_reuse({"kind": "claude", "cwd": str(tmp_path), "resume_id": "conv-1"}, lambda *a: out.append(a))
    s, existing, err = out[-1]
    assert not existing and err is None and len(spawned) == 1
    # running -> the same session, no second process
    d.create_or_reuse({"kind": "claude", "cwd": str(tmp_path), "resume_id": "conv-1"}, lambda *a: out.append(a))
    assert out[-1] == (s, True, None) and len(spawned) == 1 and len(d.sessions) == 1
    # exited -> restarted in place (same sid), resuming, with the new key
    s.fd = None
    s.on_exit(0)
    s.add_chat("user", "keep me")
    d.create_or_reuse({"kind": "claude", "cwd": str(tmp_path), "resume_id": "conv-1", "env": {"K": "v2"},
                       "key": "key2"}, lambda *a: out.append(a))
    assert out[-1] == (s, True, None) and spawned[-1] == (s.sid, True, {"K": "v2"}) and s.key == "key2"
    assert len(d.sessions) == 1 and any(c["text"] == "keep me" for c in s.chat) and s.restarts == 1
    # through handle(): the reply carries existing=True
    sent = []
    d.send = lambda c, obj: sent.append(obj)
    d.handle(None, {"op": "create", "req": 3, "kind": "claude", "cwd": str(tmp_path), "resume_id": "conv-1"})
    assert sent[-1]["t"] == "created" and sent[-1]["existing"] is True and sent[-1]["s"]["sid"] == s.sid
    d.handle(None, {"op": "create", "req": 4, "kind": "claude", "cwd": str(tmp_path)})
    assert sent[-1]["t"] == "created" and "existing" not in sent[-1] and len(d.sessions) == 2


def test_init_cmds_typed_after_first_session_start(tmp_path, monkeypatch):
    d = _daemon(tmp_path)
    monkeypatch.setattr(A.Session, "spawn", lambda self, resume=False: setattr(self, "fd", 99))
    typed = []
    monkeypatch.setattr(A.Daemon, "type_text", lambda self, s, text: typed.append(text))
    s = d.create("claude", str(tmp_path), None, None, 80, 24, init_cmds=["/effort ultracode"])
    s.event = lambda *a, **k: None
    assert s.init_cmds == ["/effort ultracode"]
    s.on_hook({"hook_event_name": "SessionStart", "session_id": "x"})
    assert s.init_cmds == [] and typed == []
    for t, fn in d.timers:
        fn()
    assert typed == ["/effort ultracode"]
    d.timers = []
    s.on_hook({"hook_event_name": "SessionStart", "session_id": "x"})    # /clear etc.: not again
    assert d.timers == []
    import pytest
    for bad in (["effort"], ["/x"] * 5, ["/" + "x" * 200], "/x", ["/a\r/b"]):
        with pytest.raises(RuntimeError):
            d.create("claude", str(tmp_path), None, None, 80, 24, init_cmds=bad)
    assert d.create("codex", str(tmp_path), None, None, 80, 24, init_cmds=["/x"]).init_cmds == []


def test_control_effort_values(tmp_path):
    d = _timer_daemon()
    typed = []
    d.type_text = lambda s, text: typed.append(text)
    _, s = _session()
    s.fd = 5
    d.control(s, "effort", "ultracode", lambda err: typed.append(err))
    assert typed == ["/effort ultracode", None]
    _, cs = _session("codex")
    restarts = []
    cs.restart = lambda env, key, resume, done: restarts.append(resume) or done(None)
    d.control(cs, "effort", "ultra", lambda err: restarts.append(err))
    assert cs.overrides == {"effort": "ultra"} and restarts == [True, None]


def _cfg(tmp_path, monkeypatch, key=None):
    cfg = {"keys": {"env": {"claude": "ANTHROPIC_AUTH_TOKEN", "codex": "OPENAI_API_KEY"},
                    "profiles": [{"name": "key1", "value": "v1"}, {"name": "key2", "value": "v2"}]},
           "machines": [{"id": "M2", "type": "ssh", "presets": {"claude": {"argv": ["nope"]}}},
                        {"id": "M1", "type": "local", "presets": {
                            "claude": {"argv": ["claude", "--settings", "~/s.json"], "key": key},
                            "codex": {"argv": ["codex", "--no-daemon"]}}}]}
    p = tmp_path / "config.json"
    p.write_text(json.dumps(cfg))
    monkeypatch.setenv("GLIMPSE_CONFIG", str(p))


def test_cmd_run_key_resolution(tmp_path, monkeypatch):
    import pytest
    _cfg(tmp_path, monkeypatch, key="key1")
    assert A.local_launch("claude") == (["claude", "--settings", "~/s.json"], "key1", {"ANTHROPIC_AUTH_TOKEN": "v1"})
    assert A.local_launch("claude", "key2")[1:] == ("key2", {"ANTHROPIC_AUTH_TOKEN": "v2"})
    assert A.local_launch("claude", "none")[1:] == (None, None)
    assert A.local_launch("codex") == (["codex", "--no-daemon"], None, None)
    assert A.local_launch("codex", "key2")[1:] == ("key2", {"OPENAI_API_KEY": "v2"})
    with pytest.raises(RuntimeError):
        A.local_launch("claude", "missing")
    monkeypatch.setenv("GLIMPSE_CONFIG", str(tmp_path / "absent.json"))
    assert A.local_launch("claude") == (["claude"], None, None)


def test_cmd_run_sends_key_and_attaches_existing(tmp_path, monkeypatch, capsys):
    _cfg(tmp_path, monkeypatch, key="key1")
    sent, attached = [], []

    class FakeConn:
        def __init__(self, sock):
            pass

        def call(self, obj, want):
            sent.append(obj)
            if obj["op"] == "hello":
                return {"t": "hello"}
            return {"t": "created", "s": {"sid": "abc"}, "existing": True}
    monkeypatch.setattr(A, "Conn", FakeConn)
    monkeypatch.setattr(A, "ensure_daemon", lambda: None)
    monkeypatch.setattr(A, "attach", lambda sid: attached.append(sid))
    monkeypatch.setattr(A.time, "sleep", lambda x: None)
    A.cmd_run(["claude", "--resume", "conv-1", "-C", str(tmp_path)])
    cr = sent[-1]
    assert cr["env"] == {"ANTHROPIC_AUTH_TOKEN": "v1"} and cr["key"] == "key1" and cr["resume_id"] == "conv-1"
    assert attached == ["abc"]
    out = capsys.readouterr().out
    assert "[glimpse] key: key1" in out and "v1" not in out and "already" in out
    A.cmd_run(["codex", "-k", "key2", "-d"])
    assert sent[-1]["key"] == "key2" and sent[-1]["env"] == {"OPENAI_API_KEY": "v2"} and attached == ["abc"]
    import pytest
    with pytest.raises(SystemExit):
        A.cmd_run(["claude", "--key", "nope"])


def test_shell_wrap_parsing():
    w = A.split_wrap_args
    tid = "01a0edaf-75de-7bd2-b706-c991c4118ecb"
    assert w("codex", ["resume", tid, "--no-daemon"]) == (True, tid, ["--no-daemon"])
    assert w("codex", ["--no-daemon"]) == (True, None, ["--no-daemon"])
    assert w("codex", ["fix the tests"]) == (True, None, ["fix the tests"])        # prompt, not a sub-command
    assert w("codex", ["resume", "--last"]) == (True, None, ["resume", "--last"])   # codex's own picker
    assert w("codex", ["exec", "hi"])[0] is False
    assert w("codex", ["login"])[0] is False
    assert w("codex", ["--version"])[0] is False
    assert w("claude", ["--resume", "abc-123", "--model", "opus"]) == (True, "abc-123", ["--model", "opus"])
    assert w("claude", ["-r", "abc-123"]) == (True, "abc-123", [])
    assert w("claude", ["--resume=abc-123"]) == (True, "abc-123", [])
    assert w("claude", ["-r"]) == (True, None, ["-r"])                              # interactive picker
    assert w("claude", ["-p", "hi"])[0] is False
    assert w("claude", ["mcp", "list"])[0] is False
    assert w("claude", []) == (True, None, [])


def test_shell_wrap_merge_argv():
    m = A.merge_wrap_argv
    assert m(["codex", "--no-daemon"], ["--no-daemon"]) == ["codex", "--no-daemon"]
    assert m(["claude", "--settings", "a.json"], ["--model", "opus"]) == ["claude", "--settings", "a.json", "--model", "opus"]
    assert m(["claude", "--settings", "a.json"], ["--settings", "b.json"]) == ["claude", "--settings", "b.json"]


def test_shell_init_defines_functions(capsys):
    A.cmd_shell_init()
    out = capsys.readouterr().out
    assert "claude() { _glimpse_wrap claude" in out and "codex() { _glimpse_wrap codex" in out
    assert "wrap \"$@\"" in out and "GLIMPSE_SID" in out
    import subprocess
    r = subprocess.run(["sh", "-n", "-c", out], capture_output=True)
    assert r.returncode == 0, r.stderr


def test_shell_init_completion_only_in_glimpse_zsh(capsys, tmp_path):
    import shutil
    import subprocess
    stub = tmp_path / "zsh-autosuggestions.zsh"
    stub.write_text('_zsh_autosuggest_start() { :; }\nGLIMPSE_SUGGEST_LOADED=1\n')
    A.cmd_shell_init([str(tmp_path / "missing.zsh"), str(stub)])
    out = capsys.readouterr().out
    probe = out + '\nprint -r -- "loaded=${GLIMPSE_SUGGEST_LOADED:-0} compdef=$(whence -w compdef) strategy=${ZSH_AUTOSUGGEST_STRATEGY}"\n'
    env = {"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if shutil.which("zsh"):
        def run(**kw):
            # -f: no rc files; the script on stdin (like an interactive shell: no ZSH_EXECUTION_STRING)
            return subprocess.run(["zsh", "-f", "-s"], input=probe, capture_output=True, text=True,
                                  env=dict(env, **kw)).stdout.strip()
        assert run(TERM_PROGRAM="glimpse") == "loaded=1 compdef=compdef: function strategy=history completion"
        assert run(TERM_PROGRAM="WarpTerminal") == "loaded=0 compdef=compdef: none strategy="
        assert run(TERM_PROGRAM="glimpse", GLIMPSE="0").startswith("loaded=1")   # (GLIMPSE=0 is about claude/codex)
    # bash (and sh) source it too: nothing zsh-only runs there, and nothing fails
    if shutil.which("bash"):
        r = subprocess.run(["bash", "-c", out + '\necho "ok ${GLIMPSE_SUGGEST_LOADED:-0}"'], capture_output=True,
                           text=True, env=dict(env, TERM_PROGRAM="glimpse"))
        assert r.stdout.strip() == "ok 0" and r.stderr == "", r.stderr


def test_language_of_daemon_texts():
    """tr(): Chinese by default (byte-identical to the source strings), English after op lang; every key has an
    English text with the same placeholders; "continue" is typed in the same language."""
    import ast
    import io
    import re
    import tokenize
    spec = re.compile(r"%[-#0 +]*\d*(?:\.\d+)?[sdrfx%]")
    src = open(A.__file__, encoding="utf-8").read()
    toks = list(tokenize.generate_tokens(io.StringIO(src).readline))
    used = {ast.literal_eval(toks[i + 2].string) for i, t in enumerate(toks)
            if t.type == tokenize.NAME and t.string == "tr" and toks[i + 1].string == "(" and toks[i + 2].type == tokenize.STRING}
    assert used and used <= set(A.EN), sorted(used - set(A.EN))
    assert all(spec.findall(k) == spec.findall(v) for k, v in A.EN.items())
    old = A.LANG
    try:
        A.LANG = "zh"
        assert A.tr("已完成本轮") == "已完成本轮" and A.continue_text() == "继续"
        assert A.tr("未知模式 %s", "x") == "未知模式 x"
        A.LANG = "en"
        assert A.tr("已完成本轮") == "Turn done" and A.continue_text() == "continue"
        assert A.tr("这个对话已经在会话 %s 中运行", "ab12") == "This conversation is already running in session ab12"
        assert A.tr("不在词典里") == "不在词典里"                      # unknown: the source text
        # a session-state error is recognised whatever the language (not by a Chinese prefix any more)
        e = A.SessionStateError(A.tr("会话已退出"))
        assert isinstance(e, str) and e == "The session exited" and isinstance(e, A.SessionStateError)
    finally:
        A.LANG = old


def test_daemon_language_op_and_persistence(tmp_path):
    d = A.Daemon.__new__(A.Daemon)
    d.sdir = str(tmp_path)
    d.order, d.sessions = [], {}

    class Mem:
        cfg = None
    d.memory = Mem()
    sent = []
    d.send = lambda c, m: sent.append(m)
    old = A.LANG
    try:
        A.LANG = "zh"
        d.handle(None, {"op": "lang", "lang": "en"})
        assert A.LANG == "en" and not [m for m in sent if m.get("t") == "error"]
        assert json.load(open(d.state_file()))["lang"] == "en"
        d.handle(None, {"op": "lang", "lang": "xx"})
        assert A.LANG == "en"
        A.LANG = "zh"                                       # a new daemon starts in Chinese ...
        d.restore_state()
        assert A.LANG == "en"                               # ... and takes the saved language back
    finally:
        A.LANG = old


def _ext_dir(tmp_path, man=None):
    """A vault-linker-like extension folder: a launcher and its extension.json (the real manifest's shape)."""
    d = tmp_path / "ext"
    d.mkdir()
    (d / "vault-linker").write_text("#!/bin/sh\n")
    (d / "vault-linker").chmod(0o755)
    (d / "extension.json").write_text(json.dumps(man or {
        "manifest": 1, "id": "vault-linker", "name": "知识库", "version": "9.9",
        "settings": {"path": {"type": "path", "required": True}, "owner": {"type": "string", "default": "me"}},
        "check_paths": ["{path}/.vault-linker"], "cli": ["{dir}/vault-linker", "--vault", "{path}", "--json"],
        "cli_ok": ["read"], "sessions": {"kinds": ["claude", "codex"], "scope": "project",
                                         "marker": [".vault-linker.json", ".git/.vault-linker.json"]},
        "mcp": {"name": "vault", "command": "{dir}/vault-linker",
                "args": ["--vault", "{path}", "mcp", "--project", "{project}", "--who", "{sid}"],
                "tools": ["vault_search", "exp_update"]},
        "prompt": "vault project {project}: exp_new before"}))
    return d


def test_extension_session_args(tmp_path):
    """A session in a registered project gets the extension's MCP server + instruction, merged with AMem's into ONE
    --mcp-config and ONE --append-system-prompt (claude) / ONE developer_instructions (codex); elsewhere nothing."""
    ext = _ext_dir(tmp_path)
    vault = tmp_path / "vault"
    (vault / ".vault-linker").mkdir(parents=True)
    proj = tmp_path / "proj"
    (proj / "src" / "deep").mkdir(parents=True)
    (proj / ".vault-linker.json").write_text(json.dumps({"id": "proj", "vault": str(vault)}))
    marks = [".vault-linker.json", ".git/.vault-linker.json"]
    assert A.ext_marker(str(proj / "src" / "deep"), marks) == ("proj", os.path.realpath(str(proj)))
    assert A.ext_marker(str(tmp_path), marks) is None
    d, s = _session("claude")
    s.cwd = str(proj / "src")
    X = A.Extensions(d)
    X.attach(s)
    assert s.ext == {} and s.vault_project is None                # nothing configured: off
    X.configure({"vault-linker": {"dir": str(ext), "settings": {}}})
    assert X.status()["vault-linker"]["on"] is False and "path" in X.status()["vault-linker"]["error"]
    X.configure({"vault-linker": {"dir": str(ext), "settings": {"path": str(tmp_path / "nope")}}})
    assert X.status()["vault-linker"]["on"] is False               # check_paths: not a vault
    X.configure({"vault-linker": {"dir": str(ext), "settings": {"path": str(vault), "junk": 1}}})
    st = X.status()["vault-linker"]
    assert st["on"] and st["version"] == "9.9" and st["name"] == "知识库"
    X.attach(s)
    assert s.ext == {"vault-linker": "proj"} and s.vault_project == "proj"
    mem = A.Memory(d)
    mem.cfg = dict(A.MEMORY_DEFAULT, enabled=True, python="/opt/py")
    s.memory_project = "proj"
    args = A.extension_args(s, mem, X)
    assert args.count("--mcp-config") == 1 and args.count("--append-system-prompt") == 1
    servers = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]
    launcher = os.path.join(os.path.realpath(str(ext)), "vault-linker")
    assert set(servers) == {"amem", "vault", "skills"} and servers["vault"]["command"] == launcher
    assert servers["vault"]["args"] == ["--vault", str(vault), "mcp", "--project", "proj", "--who", s.sid]
    prompt = args[args.index("--append-system-prompt") + 1]
    assert "AMem" in prompt and "vault project proj: exp_new" in prompt
    assert X.claude_allow(s) == ["mcp__vault__vault_search", "mcp__vault__exp_update"]
    _, cx = _session("codex")
    cx.cwd, cx.memory_project = str(proj), "proj"
    X.attach(cx)
    ca = A.extension_args(cx, mem, X)
    assert sum(1 for x in ca if x.startswith("developer_instructions=")) == 1
    assert any(x.startswith("mcp_servers.vault.command=") for x in ca) and any(x.startswith("mcp_servers.amem.") for x in ca)
    assert not any("tool_timeout_sec" in x for x in ca)          # codex's own default unless the manifest asks
    X.items["vault-linker"].man["mcp"]["timeout"] = 300
    assert "mcp_servers.vault.tool_timeout_sec=300" in A.extension_args(cx, mem, X)
    X.items["vault-linker"].man["mcp"]["timeout"] = "300; rm -rf"  # not a number: ignored
    assert not any("tool_timeout_sec" in x for x in A.extension_args(cx, mem, X))
    del X.items["vault-linker"].man["mcp"]["timeout"]
    s.memory_project = None                                       # the extension alone
    args = A.extension_args(s, mem, X)
    assert set(json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]) == {"vault", "skills"}
    s.ext = {}                                                    # neither: skills alone remain
    assert A.extension_args(s, mem, X)[0] == "--mcp-config"        # the skill server is always there
    _, sh = _session("shell")
    sh.cwd = str(proj)
    X.attach(sh)
    assert sh.ext == {}
    _, out = _session("claude")
    out.cwd = str(tmp_path)                                       # not a project: scope "project" skips it
    X.attach(out)
    assert out.ext == {}


def test_extension_manifest_checks_and_cli(tmp_path):
    """Bad manifests are refused with a reason; the CLI runs only the first words cli_ok allows; a typo in a
    placeholder shows up as an error instead of a wrong path; scope "all" reaches every AI session."""
    with pytest.raises(ValueError):
        A.ext_load(str(tmp_path / "missing"))
    bad = tmp_path / "bad"
    bad.mkdir()
    for man in ({"manifest": 2, "id": "x"}, {"manifest": 1, "id": "Bad Id"},
                {"manifest": 1, "id": "x", "mcp": {"name": "a b", "command": "c"}}):
        (bad / "extension.json").write_text(json.dumps(man))
        with pytest.raises(ValueError):
            A.ext_load(str(bad))
    d = tmp_path / "every"
    d.mkdir()
    (d / "tool").write_text("#!/bin/sh\necho '{\"args\": \"'\"$*\"'\"}'\n")
    (d / "tool").chmod(0o755)
    (d / "extension.json").write_text(json.dumps({
        "manifest": 1, "id": "every", "cli": ["{dir}/tool", "--json"], "cli_ok": ["ok"],
        "sessions": {"scope": "all"}, "prompt": "hi {sid} {typo}"}))
    dm, s = _session("codex")
    dm.bg_done = []
    dm.background = lambda f: f()
    X = A.Extensions(dm)
    X.configure({"every": {"dir": str(d)}, "gone": {"dir": str(tmp_path / "nowhere")}})
    assert X.status()["every"]["on"] and X.status()["gone"]["on"] is False
    X.attach(s)
    assert s.ext == {"every": ""}
    assert X.prompts(s) == []                                    # {typo}: left out, not a broken instruction
    got = []
    X.run("every", ["ok", "x"], lambda r, e: got.append((r, e)))
    fn, res, err = dm.bg_done.pop()
    fn(res, err)
    assert got[-1] == ({"args": "--json ok x"}, None)
    X.run("every", ["rm", "-rf"], lambda r, e: got.append((r, e)))
    assert got[-1][0] is None and got[-1][1]                       # not in cli_ok: refused before running
    X.run("gone", ["ok"], lambda r, e: got.append((r, e)))
    assert got[-1][0] is None


def test_transient_error_classification():
    t = A.is_transient_error
    assert t("stream disconnected before completion: Our servers are currently overloaded. Please try again later.")
    assert t("unexpected status 502 Bad Gateway")
    assert t("overloaded_error")
    assert not t('unexpected status 666: {"code":9000,"code_msg":"服务器异常","code_reason":"Key余额不足，无法完成当前操作"}')
    assert not t("API KEY 权限验证失败，请检查header")
    assert not t("401 Unauthorized")
    assert not t("rate limit reached for your plan quota")
    assert not t("")
    # the four wordings reported from real codex runs: all retried with "继续"
    assert t("Incomplete response returned, reason: max_output_tokens")
    assert t("Connection failed: error sending request for url (https://api.example.com/v1/responses)")
    assert t("stream disconnected before completion: Service temporarily unavailable")
    assert t("stream disconnected before completion: stream closed before response.completed")


def test_auto_continue_retries_transient_only():
    d, s = _session("codex")
    s.fd = 99
    timers, typed = [], []
    d.later = lambda delay, fn: timers.append((delay, fn))
    d.type_text = lambda ss, t: typed.append(t)
    overload = "stream disconnected before completion: Our servers are currently overloaded."
    assert s.maybe_auto_continue(overload) is False          # off by default
    s.auto_continue = True
    assert s.maybe_auto_continue(overload) is True
    assert s.status == "waiting" and timers[0][0] == 15
    timers[0][1]()
    assert typed == ["继续"] and s.status == "running"
    # no balance: never retried, the user has to act
    s.status = "error"
    assert s.maybe_auto_continue("Key余额不足，无法完成当前操作") is False
    # no limit: the backoff grows to the last delay and stays there; the user is told at the 5th error in a row and
    # then every 120 more (about hourly), but it keeps retrying
    events = []
    s.event = lambda kind, title, body: events.append((kind, title))
    for _ in range(2, 251):
        s.status = "error"
        assert s.maybe_auto_continue(overload) is True
        timers[-1][1]()
    assert s.ac_count == 250
    assert [t[0] for t in timers] == [15] + [30] * 249                             # never more than 30 s
    assert [k for k, _ in events] == ["retry"] * 3 and "125" in events[1][1]       # at 5, 125, 245
    assert all(t == "继续" for t in typed) and len(typed) == 250
    # someone typed: the count starts over (the next error waits 15 s again)
    s.user_input()
    assert s.ac_count == 0
    s.status = "error"
    assert s.maybe_auto_continue(overload) is True and timers[-1][0] == 15
    # a finished turn starts it over too; switched off, nothing is retried
    s.ac_pending = False
    s.auto_continue = False
    assert s.maybe_auto_continue(overload) is False


def test_codex_side_conversation_from_footer():
    """codex /btw (/side) opens an ephemeral fork whose messages go to no rollout: the chat would go silent and the
    status stay at the main thread's. Glimpse reads it from codex's footer (texts as codex 0.164 draws them), says so
    in the chat once when it opens and once when it closes, and auto-continue does not type into it."""
    d, s = _session("codex")
    sent = []
    d.send_subs = lambda ss, obj: sent.append(obj)

    def show(*lines):
        s.screen = A.Screen(140, 10)
        s.screen.feed("\r\n".join(lines).encode())
        s.screen_dirty = True
        s.check_mode()
    main = ("› Ask Codex to do anything", "", "  GPT-6-Astra max · ~/x",
            "  ? for shortcuts                                                ⚠ 1 warning · f2 to view")
    side = ("› Ask a follow-up question", "", "  GPT-6-Astra max · ~/x · Agent",
            "  ? for shortcuts    Side from main thread · ⌃/ to switch · ⌃c to close    ⚠ 1 warning · f2 to view")
    show(*main)
    assert s.cx_side is None and not sent
    show(*side)
    assert s.cx_side == "side" and s.info()["side"] == "side"
    assert "/btw" in sent[-1]["items"][0]["text"]
    n = len(sent)
    # ⌃/ shows the main thread while the side conversation stays open: no new chat line
    show("› Ask Codex to do anything", "", "  GPT-6-Astra max · ~/x · Main [default]",
         "  ? for shortcuts                                          ⌃/ for side    ⚠ 1 warning · f2 to view")
    assert s.cx_side == "main" and len(sent) == n
    show("› half typed", "", "  GPT-6-Astra max · ~/x", "  tab to queue message")   # hint replaced: keep what was known
    assert s.cx_side == "main"
    # a narrow terminal cuts the footer short
    show("› Ask a follow-up question", "", "  GPT-6-Astra max · Agent", "  Side from main thread · ⌃/ to switc  ⚠ 1 warning")
    assert s.cx_side == "side" and len(sent) == n
    # auto-continue does not type "继续" into the side conversation; it tries again later
    s.fd, s.auto_continue = 99, True
    timers, typed = [], []
    d.later = lambda delay, fn: timers.append((delay, fn))
    d.type_text = lambda ss, t: typed.append(t)
    assert s.maybe_auto_continue("stream disconnected before completion: Our servers are currently overloaded.") is True
    timers[-1][1]()
    assert typed == [] and s.ac_pending and len(timers) == 2
    show(*main)                                                  # Ctrl+C closed it: back on the main thread
    assert s.cx_side is None and "回到主对话" in sent[-1]["items"][0]["text"]
    timers[-1][1]()
    assert typed == ["继续"]
    # a reply that merely mentions the words is not the footer
    show("• the footer says Side from main thread · ⌃c to close", "", *main[2:])
    assert s.cx_side is None


def test_codex_async_question_card():
    """codex 0.164 asks with request_user_input_async while its turn keeps running (lines as in a real rollout):
    the question card and a question event; answering types ⇧← then the option's digit (or Other, the text, Enter);
    the answer in the rollout ("> title") or the turn's end clears it."""
    d, s = _session("codex")
    events = []
    s.event = lambda kind, title, body="": events.append((kind, body))
    s.fd = 99
    typed, timers = [], []
    s.write = lambda data: typed.append(data)
    d.later = lambda t, fn: timers.append(fn)
    title = "Which conditions are you closer to?"
    args = {"questions": [{"title": title, "options": ["Sim only", "Strong GPUs"]}]}
    call = {"type": "response_item", "payload": {"type": "function_call", "name": "request_user_input_async",
                                                 "arguments": json.dumps(args), "call_id": "c1"}}
    assert A.codex_questions(call)[0]["question"] == title
    assert A.codex_questions({"type": "event_msg", "payload": {}}) is None
    s.codex_question_line(call, [])
    q = s.question
    assert q["codex"] and q["question"] == title and [o["label"] for o in q["options"]] == ["Sim only", "Strong GPUs"]
    assert s.status == "waiting" and events == [("question", title)]
    # an option: ⇧← opens codex's picker, then its digit
    s.answer_codex_question(1)
    for fn in timers:
        fn()
    assert typed == [b"\x1b[1;2D", b"2"]
    with pytest.raises(RuntimeError):
        s.answer_codex_question(2)                     # no third option
    # the answer in the rollout, as codex records it: shown as "> question" + the answer, and the card goes away
    reply = {"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [
        {"type": "text", "text": "<send_user_message_question_reply>\n" + json.dumps(
            [{"answer": "Strong GPUs", "question": title, "questionItemId": "x"}]) +
         "\n</send_user_message_question_reply>"}]}}}
    rows = A.parse_codex_line(reply)
    assert rows == [("user", "> " + title + "\n\nStrong GPUs", {})]
    s.codex_question_line(reply, rows)
    assert s.question is None and s.status == "running"
    # asked again; this time "Other" with a typed answer (Other = the number after the options)
    s.codex_question_line(call, [])
    typed.clear(); timers.clear()
    s.answer_codex_question(text="Sim first, then real robots")
    for fn in timers:
        fn()
    assert typed == [b"\x1b[1;2D", b"3", b"Sim first, then real robots", b"\r"]
    s.codex_question_line({"type": "event_msg", "payload": {"type": "task_complete"}}, [("@done", "", {})])
    assert s.question is None and s.cx_questions == []
    with pytest.raises(RuntimeError):
        s.answer_codex_question(0)


def test_memory_project_id_and_launch_args(tmp_path):
    import subprocess
    repo = tmp_path / "work" / "checkout"
    repo.mkdir(parents=True)
    (repo / "sub").mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "git@github.com:someone/My Repo.git"], check=True)
    # same project id from any subdirectory and on any machine (from the remote name)
    assert A.memory_project_id(str(repo / "sub")) == ("My-Repo", os.path.realpath(str(repo)))
    plain = tmp_path / "plain dir"
    plain.mkdir()
    assert A.memory_project_id(str(plain))[0] == "plain-dir"
    d, s = _session("claude")
    s.cwd = str(repo)
    mem = A.Memory(d)
    mem.cfg = dict(A.MEMORY_DEFAULT, enabled=True, python="/opt/py", store=str(tmp_path / "vault"))
    captured = []
    mem.capture = lambda ss: captured.append(ss.memory_project)
    mem.attach(s)
    assert s.memory_project is None                     # not probed yet: memory stays off
    mem.version = "0.4.0"
    mem.attach(s)
    assert s.memory_project == "My-Repo" and captured == ["My-Repo"]   # earlier history imported at spawn
    args = mem.claude_args(s)
    cfg = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]["amem"]
    assert cfg["command"] == "/opt/py" and cfg["args"][-3:] == ["--project", "My-Repo", "--no-context"]
    assert "the live repository state always win" in args[args.index("--append-system-prompt") + 1]
    assert "mcp__amem__memory_save" in mem.claude_allow(s)
    c = mem.codex_args(s)
    assert 'mcp_servers.amem.command="/opt/py"' in c and any(x.startswith("developer_instructions=") for x in c)
    # a root already bound in the vault keeps that project id
    mem.set_roots({"echo-sim": {"root": str(repo)}})
    mem.attach(s)
    assert s.memory_project == "echo-sim" and mem.bound["echo-sim"] == os.path.realpath(str(repo))
    mem.roots = {}
    # a project that wires AMem itself is left alone
    (repo / ".mcp.json").write_text('{"mcpServers": {"x": {"args": ["-m", "agent_memory"]}}}')
    mem.attach(s)
    assert s.memory_project is None and mem.claude_args(s) == []
    # shells never get memory
    d2, sh = _session("shell")
    mem.attach(sh)
    assert sh.memory_project is None


def test_memory_settings_allow_merge(tmp_path):
    src = tmp_path / "s.json"
    src.write_text(json.dumps({"permissions": {"allow": ["Bash(ls:*)"]}, "env": {"A": "1"}}))
    argv, path = A.prepare_claude_argv(["claude", "--settings", str(src)], "x1", str(tmp_path),
                                       allow=["mcp__amem__memory_save"])
    merged = json.load(open(path))
    assert merged["permissions"]["allow"] == ["Bash(ls:*)", "mcp__amem__memory_save"]
    assert merged["env"] == {"A": "1"}


def test_memory_query_validation():
    d, s = _session("claude")
    mem = A.Memory(d)
    out = []
    mem.query({"action": "overview"}, lambda r, e: out.append(e))
    assert "未开启" in out[-1]
    mem.cfg["enabled"], mem.version = True, "0.4.0"
    ran = []
    mem.run = lambda args, done, timeout=60: ran.append(args)
    for bad in ({"action": "search", "project": "p", "q": ""}, {"action": "search", "project": "../x", "q": "a"},
                {"action": "budget", "budget": "20G; rm -rf"}, {"action": "nope"}):
        mem.query(bad, lambda r, e: out.append(e))
        assert out[-1]
    assert ran == []
    mem.query({"action": "search", "project": "p", "q": "build fail"}, lambda r, e: None)
    mem.query({"action": "budget", "budget": "20G"}, lambda r, e: None)
    assert ran[0] == ["search", "--project", "p", "--limit", "30", "build fail"]
    assert ran[1][:3] == ["budget", "--max-bytes", "20G"]


def test_memory_query_waits_for_the_probe():
    """Right after an agent (re)start the hub re-sends the memory settings and the phone asks for the overview at
    once: the query waits for the probe instead of failing with "AMem 还没准备好"; a failed probe answers the
    waiting query with its reason."""
    d, s = _session("claude")
    mem = A.Memory(d)
    probes, ran, out = [], [], []
    mem.exec_py = lambda args, done, fail=None, timeout=60: probes.append(done)
    mem.run = lambda args, done, timeout=60: ran.append(args) or done({"ok": args[0]}, None)
    mem.configure({"enabled": True, "python": "/opt/py"})
    assert mem.probing
    mem.query({"action": "overview"}, lambda r, e: out.append((r, e)))
    assert out == [] and len(mem.waiting) == 1                 # not "not ready": waiting
    probes.pop()('{"version": "0.4.0", "projects": {}}', None)
    assert out == [({"ok": "vault"}, None)] and mem.waiting == [] and not mem.probing
    # reconnect: probing again; this time the probe fails
    mem.configure({"enabled": True, "python": "/opt/py"})
    mem.query({"action": "overview"}, lambda r, e: out.append((r, e)))
    probes.pop()(None, "AMem 不可用")
    assert out[-1] == (None, "AMem 不可用") and mem.version is None
    mem.configure({"enabled": False})
    mem.query({"action": "overview"}, lambda r, e: out.append((r, e)))
    assert "未开启" in out[-1][1]


def test_daemon_saves_and_restores_live_sessions(tmp_path, monkeypatch):
    d = A.Daemon("@unused", str(tmp_path))
    live = A.Session(d, "a1b2c3", "codex", "codex · x", str(tmp_path), ["codex", "--no-daemon"], 100, 30)
    live.fd, live.agent_session_id, live.key, live.auto_continue = 5, "019a-conv", "key3", True
    live.overrides = {"model": "gpt-x"}
    gone = A.Session(d, "dddddd", "claude", "n", str(tmp_path), ["claude"], 80, 24)
    gone.agent_session_id = "c-conv"                    # exited: not restored
    shell = A.Session(d, "eeeeee", "shell", "n", str(tmp_path), [], 80, 24)
    shell.fd = 6
    for s in (live, gone, shell):
        d.sessions[s.sid] = s
        d.order.append(s.sid)
    live.env = {"OPENAI_API_KEY": "sk-secret-value"}
    d.save_state()
    raw = (tmp_path / "sessions.json").read_text()
    assert "sk-secret-value" not in raw and oct(os.stat(tmp_path / "sessions.json").st_mode & 0o777) == "0o600"
    saved = json.loads(raw)["sessions"]
    assert [r["sid"] for r in saved] == ["a1b2c3"]
    # a new daemon resumes it under the same sid, key looked up again by name
    d2 = A.Daemon("@unused", str(tmp_path))
    calls = []

    def fake_create(kind, cwd, name, args, cols, rows, env=None, key=None, resume_id=None, init_cmds=None,
                    sid=None, overrides=None, codex_use=None):
        calls.append((kind, args, key, env, resume_id, sid, overrides))
        s = A.Session(d2, sid, kind, name, cwd, args, cols, rows)
        d2.sessions[sid] = s
        return s
    d2.create = fake_create
    monkeypatch.setattr(A, "local_launch", lambda kind, key: (["codex"], key, {"OPENAI_API_KEY": "fresh"}))
    d2.restore_state()
    assert calls == [("codex", ["codex", "--no-daemon"], "key3", {"OPENAI_API_KEY": "fresh"}, "019a-conv",
                      "a1b2c3", {"model": "gpt-x"})]
    assert d2.sessions["a1b2c3"].auto_continue is True
    assert "自动恢复" in d2.sessions["a1b2c3"].chat[-1]["text"]
    # a key removed from config.json: resumed without a key instead of failing
    calls.clear()
    d3 = A.Daemon("@unused", str(tmp_path))
    d3.create = fake_create

    def no_key(kind, key):
        raise RuntimeError("no key")
    monkeypatch.setattr(A, "local_launch", no_key)
    (tmp_path / "sessions.json").write_text(raw)
    d3.restore_state()
    assert calls[0][2] is None and calls[0][3] is None


def test_claude_stop_failure_no_balance_is_not_retried():
    d, s = _session("claude")
    s.fd, s.auto_continue = 99, True
    timers = []
    d.later = lambda delay, fn: timers.append((delay, fn))
    s.poll_tail = lambda: None
    # the hook only says server_error; the reason is in the last assistant message
    s.on_hook({"hook_event_name": "StopFailure", "error": "server_error", "error_details": "",
               "last_assistant_message": "API Error: 500 Key余额不足，无法完成当前操作. This is a server-side issue"})
    assert timers == [] and s.status == "error"
    # same category with a transient message is retried
    s.status = "running"
    s.on_hook({"hook_event_name": "StopFailure", "error": "server_error", "error_details": "",
               "last_assistant_message": "API Error: 529 Overloaded"})
    assert len(timers) == 1 and s.status == "waiting"
    # no message in the hook: the transcript preview is used
    s.ac_pending, s.status, timers[:] = False, "running", []
    s.preview = "API Error: 401 权限验证失败"
    s.on_hook({"hook_event_name": "StopFailure", "error": "server_error"})
    assert timers == [] and s.status == "error"


def test_memory_probe_reports_bound_projects(tmp_path, monkeypatch):
    # the probe output carries the bound folders, so the very first session after start uses them
    d, s = _session("codex")
    mem = A.Memory(d)
    root = tmp_path / "sim"
    root.mkdir()
    out = json.dumps({"version": "0.4.0", "projects": {"echo-sim": {"root": str(root)}}})
    mem.exec_py = lambda args, done, fail=None, timeout=60: done(out, None)
    mem.run = lambda args, done, timeout=60: None
    mem.configure({"enabled": True, "python": "/x/py"})
    assert mem.version == "0.4.0" and mem.roots == {os.path.realpath(str(root)): "echo-sim"}
    s.cwd = str(root)
    mem.capture = lambda ss: None
    mem.attach(s)
    assert s.memory_project == "echo-sim"


class MenuDaemon(FakeDaemon):
    """Runs later() callbacks immediately in order; type_text records the command."""
    def __init__(self):
        FakeDaemon.__init__(self)
        self.q, self.typed = [], []

    def later(self, delay, fn):
        self.q.append(fn)

    def type_text(self, s, text):
        self.typed.append(text)

    def run(self, n=400):
        while self.q and n:
            self.q.pop(0)()
            n -= 1


def _codex_with_menus(menus):
    """A codex session whose screen shows menus[k] after the k-th selection key."""
    d = MenuDaemon()
    s = A.Session(d, "s1", "codex", "n", "/", ["codex"], 80, 24)
    s.fd, s.status = 99, "idle"
    keys = []
    state = {"k": 0}

    def write(b):
        keys.append(b)
        if b in (b"\r", b"s"):
            state["k"] += 1
    s.write = write
    s.check_menu = lambda t=None: setattr(s, "menu", menus[state["k"]] if state["k"] < len(menus) else None)
    return d, s, keys


def _menu(title, labels, cur=0, current=None):
    return {"kind": "list", "title": title, "cursor": cur,
            "options": [{"i": i, "label": l, "current": l == current} for i, l in enumerate(labels)]}


def test_codex_model_and_effort_switch_in_session():
    models = _menu("Select Model and Effort", ["GPT-6.1-Sol", "GPT-6-Astra (current)", "GPT-6-Luna"], 1, "GPT-6-Astra (current)")
    levels = _menu("Select Reasoning Level for GPT-6-Luna", ["Low (default)", "Medium", "High", "Extra high", "More reasoning…"], 0)
    d, s, keys = _codex_with_menus([models, levels])
    out = []
    d.walk_menus = A.Daemon.walk_menus.__get__(d)
    A.Daemon.codex_set_model(d, s, "gpt-6-luna", "xhigh", out.append)
    d.run()
    assert d.typed == ["/model"] and out == [None]
    # model: one down from the cursor (Astra -> Luna) + Enter; effort: three down + "s" (this session only)
    assert keys == [b"\x1b[B", b"\r", b"\x1b[B", b"\x1b[B", b"\x1b[B", b"s"]


def test_codex_max_effort_goes_through_advanced_menu():
    models = _menu("Select Model and Effort", ["GPT-6-Astra (current)"], 0, "GPT-6-Astra (current)")
    levels = _menu("Select Reasoning Level for GPT-6-Astra", ["Low", "Medium", "High", "Extra high", "More reasoning…"], 0)
    adv = _menu("Advanced Reasoning", ["Max", "Ultra"], 0)
    d, s, keys = _codex_with_menus([models, levels, adv])
    out = []
    d.walk_menus = A.Daemon.walk_menus.__get__(d)
    A.Daemon.codex_set_model(d, s, None, "ultra", out.append)    # keep the current model
    d.run()
    assert out == [None]
    # current model: Enter; "More reasoning…" is four down + Enter; Ultra one down + "s"
    assert keys == [b"\r"] + [b"\x1b[B"] * 4 + [b"\r"] + [b"\x1b[B", b"s"]


def test_codex_permissions_presets_and_missing_combination():
    perms = _menu("Update Model Permissions", ["Ask for approval (current)", "Approve for me", "Full Access", "Read Only"],
                  0, "Ask for approval (current)")
    d, s, keys = _codex_with_menus([perms])
    out = []
    d.walk_menus = A.Daemon.walk_menus.__get__(d)
    A.Daemon.codex_set_permissions(d, s, "sandbox", "read-only", out.append)
    d.run()
    assert out == [None] and keys == [b"\x1b[B"] * 3 + [b"\r"]
    assert s.cx_mode["sandbox"] == "read-only" and s.cx_mode["approval"] == "on-request"
    # never + workspace-write: no such preset -> error, so the caller restarts with -a never
    d, s, keys = _codex_with_menus([perms])
    d.walk_menus = A.Daemon.walk_menus.__get__(d)
    out = []
    A.Daemon.codex_set_permissions(d, s, "approval", "never", out.append)
    d.run()
    assert out and out[0] and "没有这个选项" in out[0] and keys[0] == b"\x1b"


def test_codex_menu_walk_refuses_while_busy():
    d, s, keys = _codex_with_menus([])
    s.status = "running"
    out = []
    d.walk_menus = A.Daemon.walk_menus.__get__(d)
    A.Daemon.codex_set_model(d, s, "x", "low", out.append)
    assert out and out[0].startswith("会话") and d.typed == []


def test_toml_tables_and_codex_hot_provider(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    home.mkdir()
    (home / "config.toml").write_text('''model = "gpt-x"
model_provider = "relay"   # comment
[model_providers.relay]
name = "Relay"
base_url = "https://relay.example/v1"
env_key = "V_API_KEY"
wire_api = "responses"
request_max_retries = 0
[model_providers.relay.http_headers]
X-Team = "a#b"
[projects."/x"]
trust_level = "trusted"
''')
    monkeypatch.setenv("CODEX_HOME", str(home))
    t = A.toml_tables((home / "config.toml").read_text())
    assert t[""]["model_provider"] == '"relay"' and t["model_providers.relay.http_headers"]["X-Team"] == '"a#b"'
    args = A.codex_hot_provider(["codex", "--no-daemon"], "V_API_KEY")
    pairs = [args[i + 1] for i in range(0, len(args), 2)]
    assert pairs[0] == 'model_provider="relay-glimpse"'
    assert 'model_providers.relay-glimpse.base_url="https://relay.example/v1"' in pairs
    assert 'model_providers.relay-glimpse.http_headers.X-Team="a#b"' in pairs
    assert not any("env_key" in p for p in pairs)
    assert 'model_providers.relay-glimpse.auth.command="/bin/cat"' in pairs and any("{KEYFILE}" in p for p in pairs)
    # a different key variable, an explicit provider / profile on the command line: not ours to rewrite
    assert A.codex_hot_provider(["codex"], "OPENAI_API_KEY") is None
    assert A.codex_hot_provider(["codex", "-p", "work"], "V_API_KEY") is None
    assert A.codex_hot_provider(["codex", "-c", 'model_provider="x"'], "V_API_KEY") is None


def test_cold_restart_does_not_swap_live(tmp_path, monkeypatch):
    # after a key that failed, claude would keep the old key for the next message: cold restarts the process
    d = _daemon(tmp_path)
    s = A.Session(d, "s1", "claude", "n", str(tmp_path), ["claude"], 80, 24)
    s.fd, s.key_file, s.env = 7, str(tmp_path / "key-s1"), {"ANTHROPIC_AUTH_TOKEN": "old"}
    (tmp_path / "key-s1").write_text("old")
    killed, done = [], []
    monkeypatch.setattr(d, "kill", lambda ss: killed.append(ss.sid))
    s.restart({"ANTHROPIC_AUTH_TOKEN": "new"}, "k2", True, lambda e: done.append(e), cold=True)
    assert killed == ["s1"] and s.restart_req is not None and s.env == {"ANTHROPIC_AUTH_TOKEN": "new"} and s.key == "k2"
    assert done == []                                       # answered once the new process runs
    killed.clear()
    s.restart_req = None
    s.restart({"ANTHROPIC_AUTH_TOKEN": "newer"}, "k3", True, lambda e: done.append(e))
    assert killed == [] and done == [None] and (tmp_path / "key-s1").read_text() == "newer"     # live swap


def test_codex_starts_without_the_upgrade_prompt():
    _, s = _session("codex")
    s.argv = ["codex"]
    assert "check_for_update_on_startup=false" in s.launch_argv()


def test_a_missing_program_keeps_the_conversation_id(tmp_path, monkeypatch):
    # exit 127 is the shell saying it cannot run codex (a half-finished `npm install -g @openai/codex`), not
    # "conversation not found": the thread id must survive so a restart can resume it
    d, s = _session("codex")
    s.d.sdir = None
    again = []
    monkeypatch.setattr(A.Session, "_respawn", lambda self, resume, done: again.append(resume))
    s.agent_session_id, s.resumed_at, s.fd = "tid-1", A.now(), 7
    s.on_exit(127)
    assert s.agent_session_id == "tid-1" and again == []            # kept, and no fresh conversation started
    assert s.status == "error" and "127" in s.detail
    # a real "conversation not found" still falls back to a new conversation
    s.resumed_at, s.fd = A.now(), 7
    s.on_exit(1)
    assert s.agent_session_id is None and again == [False]


def test_a_failed_resume_of_a_conversation_on_disk_keeps_it(tmp_path, monkeypatch):
    # codex on the official platform exits at once when its ChatGPT login times out ("workspace routing discovery
    # timed out"): the conversation is fine, so it must not be swapped for a new one
    monkeypatch.setenv("HOME", str(tmp_path)); monkeypatch.delenv("CODEX_HOME", raising=False)
    import time
    _rollout_in(tmp_path / ".codex", time.time(), "tid-ok", str(tmp_path))
    d, s = _session("codex")
    s.d.sdir = None
    again = []
    monkeypatch.setattr(A.Session, "_respawn", lambda self, resume, done: again.append(resume))
    s.agent_session_id, s.resumed_at, s.fd = "tid-ok", A.now(), 7
    s.on_exit(1)
    assert s.agent_session_id == "tid-ok" and again == [] and s.status == "error" and "1" in s.detail
    # claude: the transcript under ~/.claude/projects
    d, c = _session("claude")
    c.d.sdir = None
    tr_ = tmp_path / ".claude" / "projects" / "-x" / "cid-1.jsonl"
    tr_.parent.mkdir(parents=True); tr_.write_text("{}\n")
    c.agent_session_id, c.resumed_at, c.fd = "cid-1", A.now(), 7
    monkeypatch.setattr(A.Session, "_respawn", lambda self, resume, done: again.append(resume))
    c.on_exit(1)
    assert c.agent_session_id == "cid-1" and again == []
    c.agent_session_id, c.resumed_at, c.fd = "cid-gone", A.now(), 7
    c.on_exit(1)
    assert c.agent_session_id is None and again == [False]


def test_hot_key_claude_settings_and_swap(tmp_path):
    src = tmp_path / "s.json"
    src.write_text(json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": "placeholder-old", "ANTHROPIC_BASE_URL": "https://relay"}}))
    d, s = _session("claude")
    d.sdir = str(tmp_path)
    s.env = {"ANTHROPIC_AUTH_TOKEN": "placeholder-one"}
    s.key = "key1"
    hot = s.hot_key_setup(["claude", "--settings", str(src)])
    assert hot and "ANTHROPIC_AUTH_TOKEN" in hot[0] and hot[1] == []
    kf = s.key_file
    assert open(kf).read() == "placeholder-one" and oct(os.stat(kf).st_mode & 0o777) == "0o600"
    argv, path = A.prepare_claude_argv(["claude", "--settings", str(src)], "x1", str(tmp_path), None, key_file=kf)
    merged = json.load(open(path))
    raw = open(path).read()
    assert "placeholder-one" not in raw and "placeholder-old" not in raw     # no token in the settings file
    assert merged["apiKeyHelper"].endswith(kf) and merged["env"]["ANTHROPIC_BASE_URL"] == "https://relay"
    assert merged["env"]["CLAUDE_CODE_API_KEY_HELPER_TTL_MS"] == A.CLAUDE_HELPER_TTL_MS
    # live swap rewrites the file; the process keeps running
    s.fd = 7
    assert s.swap_key({"ANTHROPIC_AUTH_TOKEN": "placeholder-two"}, "key2") is True
    assert open(kf).read() == "placeholder-two" and s.key == "key2" and s.info()["hot_key"] is True
    assert "已切换到 key2" in s.chat[-1]["text"]
    assert s.swap_key({"OTHER": "x"}, "k") is False                  # a different variable: restart needed
    # restart(env, key, resume=True) on a hot session swaps instead of restarting
    out = []
    s.restart({"ANTHROPIC_AUTH_TOKEN": "placeholder-three"}, "key3", True, out.append)
    assert out == [None] and s.restarts == 0 and open(kf).read() == "placeholder-three"
    # exit removes the key file
    s.on_exit(0)
    assert not os.path.exists(kf) and s.key_file is None


def test_no_hot_key_without_a_glimpse_key():
    d, s = _session("claude")
    assert s.hot_key_setup(["claude"]) is None and s.key_file is None
    s.env = {"SOMETHING_ELSE": "x"}
    assert s.hot_key_setup(["claude"]) is None



# ---- one conversation store (~/.codex) for both codex platforms; 乐玩云 only adds its provider config
RELAY_CFG = ('model = "gpt-x"\nmodel_provider = "relay"\n[model_providers.relay]\nname = "R"\n'
             'base_url = "https://r.example/v1"\nenv_key = "V_API_KEY"\nwire_api = "responses"\n'
             '[model_providers.relay.http_headers]\nX-Org = "o"\n')


def _homes(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False); monkeypatch.delenv("GLIMPSE_CODEX_HOME", raising=False)
    import time
    return time.time(), tmp_path / ".codex", tmp_path / ".glimpse" / "codex-home"


def _rollout_in(home, t, tid, cwd, mtime=None, title="fix the bug", provider=None):
    """A rollout file with a first prompt, in the day directory the agent looks at for `home`."""
    d = pathlib.Path(A.codex_day_dirs(t, 1, str(home))[0])
    meta = _codex_meta(tid, cwd, t, **({"model_provider": provider} if provider else {}))
    f = _jsonl(d / _rollout_name(t, tid), [meta, _user_item(title, t + 1)])
    if mtime:
        os.utime(f, (mtime, mtime))
    return f


def test_every_codex_session_keeps_its_conversations_in_one_home(tmp_path, monkeypatch):
    t, off, gl = _homes(tmp_path, monkeypatch)
    assert A.codex_home() == str(off) and A.codex_conf_home() == str(gl)
    # the user's own CODEX_HOME is the store; Glimpse's config home exported by an older session's shell is not
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "custom"))
    assert A.codex_home() == str(tmp_path / "custom")
    monkeypatch.setenv("CODEX_HOME", str(gl))
    assert A.codex_home() == str(off)
    monkeypatch.setenv("GLIMPSE_CODEX_HOME", str(tmp_path / "elsewhere"))
    assert A.codex_conf_home() == str(tmp_path / "elsewhere")


def test_a_new_relay_config_home_holds_only_a_config(tmp_path, monkeypatch):
    t, off, gl = _homes(tmp_path, monkeypatch)
    off.mkdir()
    (off / "config.toml").write_text('model = "gpt-x"\n')
    _rollout_in(off, t, "c1", str(tmp_path))
    assert A.ensure_codex_conf() == str(gl)
    assert sorted(os.listdir(gl)) == ["config.toml"] and (gl / "config.toml").read_text() == 'model = "gpt-x"\n'
    assert oct(os.stat(gl / "config.toml").st_mode & 0o777) == "0o600"
    (gl / "config.toml").write_text(RELAY_CFG)                         # the user points it at the relay
    A.ensure_codex_conf()
    assert (gl / "config.toml").read_text() == RELAY_CFG              # never overwritten


def test_the_old_full_copy_is_merged_back_once_without_losing_anything(tmp_path, monkeypatch):
    t, off, gl = _homes(tmp_path, monkeypatch)
    cwd = str(tmp_path)
    same_o = _rollout_in(off, t, "same", cwd)
    _rollout_in(gl, t, "same", cwd)                                   # copied unchanged
    # went on in the copy after it was made: the shared file is its beginning -> the longer one comes over
    grew_o, grew_g = _rollout_in(off, t, "grew", cwd), _rollout_in(gl, t, "grew", cwd)
    with open(grew_g, "a") as f:
        f.write('{"more": "in the copy"}\n')
    # went on in the shared home: stays
    on_o = _rollout_in(off, t, "went-on", cwd)
    _rollout_in(gl, t, "went-on", cwd)
    with open(on_o, "a") as f:
        f.write('{"more": "in the app"}\n')
    # went on differently in both: the shared home's version stays, the copy is left on disk
    both_o, both_g = _rollout_in(off, t, "forked", cwd), _rollout_in(gl, t, "forked", cwd)
    with open(both_o, "a") as f:
        f.write('{"a": 1}\n')
    with open(both_g, "a") as f:
        f.write('{"b": 2}\n')
    only_g = _rollout_in(gl, t, "only-copy", cwd)                      # started in the copy
    (off / "history.jsonl").write_text('{"ts":1,"text":"a"}\n')
    (gl / "history.jsonl").write_text('{"ts":1,"text":"a"}\n{"ts":2,"text":"b"}\n')
    (gl / A.CODEX_MARKER).write_text("copied\n")
    before = {p: pathlib.Path(p).read_bytes() for p in (same_o, on_o, both_o)}

    A.merge_codex_store()
    assert grew_o.read_bytes() == grew_g.read_bytes()
    assert (off / only_g.relative_to(gl)).read_bytes() == only_g.read_bytes()
    for p_, data in before.items():
        assert pathlib.Path(p_).read_bytes() == data
    assert (off / "history.jsonl").read_text() == '{"ts":1,"text":"a"}\n{"ts":2,"text":"b"}\n'
    assert both_g.exists() and "1 that went on differently" in (gl / A.CODEX_MERGED).read_text()
    assert not list(off.rglob("*.glimpse-tmp"))
    # once: later writes to the copy are not merged again
    with open(only_g, "a") as f:
        f.write('{"late": 1}\n')
    A.merge_codex_store()
    assert b"late" not in (off / only_g.relative_to(gl)).read_bytes()


def test_no_merge_without_an_old_copy(tmp_path, monkeypatch):
    t, off, gl = _homes(tmp_path, monkeypatch)
    _rollout_in(gl, t, "x", str(tmp_path))                            # no marker: not a copy made by Glimpse
    A.merge_codex_store()
    assert not off.exists() and not (gl / A.CODEX_MERGED).exists()


def _spawned(tmp_path, monkeypatch, use, env=None):
    d = _daemon(tmp_path)

    class Stop(Exception):
        pass
    got = {}
    monkeypatch.setattr(A.pty, "fork", lambda: (0, 0))
    monkeypatch.setattr(os, "execvpe", lambda f, a, e: got.update(argv=a, env=e) or (_ for _ in ()).throw(Stop()))
    monkeypatch.setattr(os, "chdir", lambda p: None)
    monkeypatch.setattr(os, "_exit", lambda c: (_ for _ in ()).throw(Stop()))
    s = A.Session(d, "dddddd", "codex", "x", str(tmp_path), ["codex"], 80, 24)
    s.codex_use = use
    if env:
        s.env = dict(env)
    with pytest.raises(Stop):
        s.spawn(resume=False)
    return s, got


def test_both_platforms_run_in_the_shared_home_and_differ_only_in_config(tmp_path, monkeypatch):
    t, off, gl = _homes(tmp_path, monkeypatch)
    off.mkdir()
    (off / "config.toml").write_text('model = "gpt-x"\n')
    gl.mkdir(parents=True)
    (gl / "config.toml").write_text(RELAY_CFG)
    monkeypatch.setenv("CODEX_HOME", str(gl))                         # the rc files of an older session say this
    s, got = _spawned(tmp_path, monkeypatch, "official")
    assert got["env"]["CODEX_HOME"] == str(off) and 'export CODEX_HOME="$GLIMPSE_CODEX_HOME_SET"' in got["argv"][4]
    assert not any("model_provider" in a for a in got["argv"])        # the store's own config: ChatGPT login
    # 乐玩云 with the key in the environment: the relay's provider on the command line, env_key and all
    s, got = _spawned(tmp_path, monkeypatch, "glimpse", {"OTHER": "1", "V_API_KEY": "k"})
    argv = got["argv"]
    assert got["env"]["CODEX_HOME"] == str(off)
    for want in ('model_provider="relay"', 'model_providers.relay.base_url="https://r.example/v1"',
                 'model_providers.relay.env_key="V_API_KEY"', 'model_providers.relay.http_headers.X-Org="o"'):
        assert want in argv, want
    # 乐玩云 with a hot key: the key-file clone of the relay provider, also from Glimpse's config
    s, got = _spawned(tmp_path, monkeypatch, "glimpse", {"V_API_KEY": "k"})
    argv = got["argv"]
    assert got["env"]["CODEX_HOME"] == str(off) and 'model_provider="relay-glimpse"' in argv
    assert 'model_providers.relay-glimpse.base_url="https://r.example/v1"' in argv
    assert not any("relay-glimpse.env_key" in a for a in argv) and "V_API_KEY" not in got["env"]
    # the preset steering providers itself is left alone
    assert A.codex_relay_args(["codex", "-c", "model_provider=x"], str(gl)) == []
    # a relay session never loads the store's ChatGPT login (it made codex call chatgpt.com before every turn);
    # the official platform does
    assert 'cli_auth_credentials_store="ephemeral"' in argv
    s, got = _spawned(tmp_path, monkeypatch, "official")
    assert not any("cli_auth_credentials_store" in a for a in got["argv"])


def _bound_session(tmp_path, monkeypatch, tid, provider, use, env=None):
    """Spawn a resumed codex session whose conversation is bound to `provider`; returns (session, argv, env)."""
    t, off, gl = _homes(tmp_path, monkeypatch)
    off.mkdir(exist_ok=True)
    (off / "config.toml").write_text('model = "gpt-x"\n')
    gl.mkdir(parents=True, exist_ok=True)
    (gl / "config.toml").write_text(RELAY_CFG)
    if provider:
        _rollout_in(off, t, tid, str(tmp_path), provider=provider)
    d = _daemon(tmp_path)

    class Stop(Exception):
        pass
    got = {}
    monkeypatch.setattr(A.pty, "fork", lambda: (0, 0))
    monkeypatch.setattr(os, "execvpe", lambda f, a, e: got.update(argv=a, env=e) or (_ for _ in ()).throw(Stop()))
    monkeypatch.setattr(os, "chdir", lambda p: None)
    monkeypatch.setattr(os, "_exit", lambda c: (_ for _ in ()).throw(Stop()))
    s = A.Session(d, "dddddd", "codex", "x", str(tmp_path), ["codex"], 80, 24)
    s.codex_use, s.agent_session_id = use, tid
    if env:
        s.env = dict(env)
    with pytest.raises(Stop):
        s.spawn(resume=True)
    return s, got["argv"], got["env"]


def test_a_resumed_conversation_runs_under_the_provider_id_it_is_bound_to(tmp_path, monkeypatch):
    # codex refuses another id ("Cannot change this thread's model provider") and an undefined one ("no longer
    # configured"): a thread started with the hot-key clone must get the relay under that same name, key or not
    s, argv, env = _bound_session(tmp_path, monkeypatch, "t-hot", "relay-glimpse", "glimpse")
    assert 'model_provider="relay-glimpse"' in argv and 'model_providers.relay-glimpse.env_key="V_API_KEY"' in argv
    assert 'model_provider="relay"' not in argv and argv[-2:] == ["resume", "t-hot"]
    # a thread started before hot keys existed (id "relay"), now with a hot key: the key-file clone under "relay"
    s, argv, env = _bound_session(tmp_path, monkeypatch, "t-old", "relay", "glimpse", {"V_API_KEY": "k"})
    assert 'model_provider="relay"' in argv and 'model_providers.relay.auth.command="/bin/cat"' in argv
    assert not any(".env_key=" in a for a in argv) and "V_API_KEY" not in env
    # a new conversation (nothing to resume) keeps the usual names
    s, argv, env = _bound_session(tmp_path, monkeypatch, "t-none", None, "glimpse")
    assert s.codex_bound is None and 'model_provider="relay"' in argv


def test_the_bound_provider_comes_from_codex_thread_database_first(tmp_path, monkeypatch):
    # flowmatchingnoise: started as "funcloud" (session_meta), continued with the hot-key clone; codex's threads
    # table says "funcloud-glimpse" and checks the resume against that
    import sqlite3, time
    t, off, gl = _homes(tmp_path, monkeypatch)
    _rollout_in(off, time.time(), "t-db", str(tmp_path), provider="relay")
    assert A.codex_thread_provider("t-db") == "relay"                  # no database: the rollout
    db = sqlite3.connect(str(off / "state_5.sqlite"))
    db.execute("create table threads (id text primary key, model_provider text)")
    db.execute("insert into threads values ('t-db', 'relay-glimpse'), ('t-bad', 'x y')")
    db.commit(); db.close()
    assert A.codex_thread_provider("t-db") == "relay-glimpse"
    assert A.codex_thread_provider("t-bad") is None and A.codex_thread_provider("../x") is None
    (off / "state_4.sqlite").write_text("not a database")              # an older, broken one is ignored
    assert A.codex_thread_provider("t-db") == "relay-glimpse"


def test_a_relay_conversation_moves_to_the_official_platform_under_its_own_id(tmp_path, monkeypatch):
    s, argv, env = _bound_session(tmp_path, monkeypatch, "t-r", "relay-glimpse", "official", {"V_API_KEY": "k"})
    # that id becomes the ChatGPT-login provider; nothing of the relay (its address, its key file) comes along
    for want in ('model_provider="relay-glimpse"', 'model_providers.relay-glimpse.requires_openai_auth=true',
                 'model_providers.relay-glimpse.base_url="https://chatgpt.com/backend-api/codex"'):
        assert want in argv, want
    assert not any("r.example" in a or "auth.command" in a for a in argv) and s.key_file is None
    # a conversation of the official platform itself (built-in id) gets no provider args at all
    s, argv, env = _bound_session(tmp_path, monkeypatch, "t-o", "openai", "official")
    assert not any("model_provider" in a for a in argv)


def test_an_official_conversation_cannot_move_to_the_relay(tmp_path, monkeypatch):
    # built-in ids cannot be redefined, so codex would refuse it: continued on the official platform, and said so
    s, argv, env = _bound_session(tmp_path, monkeypatch, "t-o", "openai", "glimpse", {"V_API_KEY": "k"})
    assert s.codex_use == "official" and not any("model_provider" in a for a in argv)
    assert "Codex 不允许换到乐玩云" in s.chat[-1]["text"] and s.key_file is None
    # the switch op refuses it up front and leaves the session alone
    d = s.d
    d.sessions[s.sid] = s
    sent = []
    d.send = lambda c, obj: sent.append(obj)
    monkeypatch.setattr(d, "kill", lambda ss: sent.append("killed"))
    d.handle(None, {"op": "restart", "sid": s.sid, "req": 1, "resume": True, "codex_home": "glimpse"})
    assert sent and sent[-1]["t"] == "error" and "不允许" in sent[-1]["msg"] and s.codex_use == "official"


SCUTIL = """<dictionary> {
  ExceptionsList : <array> {
    0 : 127.0.0.1
    1 : *.local
    2 : bad host;rm
  }
  HTTPEnable : 1
  HTTPPort : 7890
  HTTPProxy : 192.168.39.105
  HTTPSEnable : 1
  HTTPSPort : 7891
  HTTPSProxy : 192.168.39.105
  SOCKSEnable : 1
  SOCKSPort : 7890
  SOCKSProxy : 192.168.39.105
}"""


def test_gemini_session_runs_on_the_computers_own_login(tmp_path, monkeypatch):
    # an old saved session or a stale hub may still pass a key: agy gets neither the key nor a proxy, and keeps HOME
    t, off, gl = _homes(tmp_path, monkeypatch)
    for v in A.PROXY_VARS + ("GEMINI_API_KEY",):
        monkeypatch.delenv(v, raising=False)
    d = _daemon(tmp_path)
    monkeypatch.setattr(A.Session, "spawn", lambda self, resume=False: setattr(self, "fd", 99) or setattr(self, "pid", 1))
    monkeypatch.setattr(d.sel, "register", lambda *a, **k: None, raising=False)
    s = d.create("gemini", str(tmp_path), None, ["agy"], 80, 24, {"GEMINI_API_KEY": "AQ.x", "HTTPS_PROXY": "http://127.0.0.1:7890"},
                 "old-gemini", sid="aaaaaa")
    assert s.env == {} and s.key is None
    s.restart({"GEMINI_API_KEY": "AQ.y"}, "k", True, lambda e: None)
    assert s.env == {} and s.key is None



def test_gemini_spawn_has_no_key_and_no_proxy(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for v in A.PROXY_VARS + ("GEMINI_API_KEY",):
        monkeypatch.delenv(v, raising=False)

    class Stop(Exception):
        pass
    got = {}
    monkeypatch.setattr(A.pty, "fork", lambda: (0, 0))
    monkeypatch.setattr(os, "execvpe", lambda f, a, e: got.update(argv=a, env=e) or (_ for _ in ()).throw(Stop()))
    monkeypatch.setattr(os, "chdir", lambda p: None)
    monkeypatch.setattr(os, "_exit", lambda c: (_ for _ in ()).throw(Stop()))
    g = A.Session(_daemon(tmp_path), "bbbbbb", "gemini", "x", str(tmp_path), ["agy"], 80, 24)
    g.env = {"GEMINI_API_KEY": "AQ.z"}              # even if one got in somehow
    with pytest.raises(Stop):
        g.spawn(resume=False)
    assert "GEMINI_API_KEY" not in got["env"] and not any(v in got["env"] for v in A.PROXY_VARS)
    assert got["env"]["HOME"] == str(tmp_path) and got["env"]["GEMINI_CLI_TRUST_WORKSPACE"] == "true"
    assert "GEMINI_API_KEY" not in got["argv"][4]
    # gli run gemini --key ...: refused, and the preset key is ignored
    assert A.local_launch("gemini")[1:] == (None, None)


def _png(w=4, h=4):
    import struct, zlib
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * w for _ in range(h))
    ch = lambda t_, d: struct.pack(">I", len(d)) + t_ + d + struct.pack(">I", zlib.crc32(t_ + d) & 0xffffffff)
    return b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + ch(b"IDAT", zlib.compress(raw)) + ch(b"IEND", b"")


def test_uploads_are_saved_in_the_project_out_of_git_and_managed(tmp_path):
    import base64
    proj = tmp_path / "proj"; proj.mkdir()
    b64 = lambda data: {"data": base64.b64encode(data).decode()}
    paths = A.upload_save(str(proj), [b64(_png()), b64(b"\xff\xd8\xff\xe0" + b"x" * 50)], t=1796000000)
    assert len(paths) == 2 and all(p.startswith(".glimpse/uploads/") for p in paths)
    assert paths[0].endswith(".png") and paths[1].endswith(".jpg")
    assert (proj / ".glimpse/uploads/.gitignore").read_text().splitlines()[-1] == "*"       # out of git
    assert (proj / paths[0]).read_bytes() == _png()
    listed = A.upload_list(str(proj))
    assert sorted(x["path"] for x in listed) == sorted(paths) and all(x["size"] > 0 for x in listed)
    r = A.upload_read(str(proj), paths[0])
    assert r["mime"] == "image/png" and base64.b64decode(r["data"]) == _png()
    # the type comes from the bytes, not the name; junk, too many and too large are refused, nothing half written
    for bad in ([b64(b"<svg onload=x>")], [b64(_png())] * (A.UPLOAD_COUNT + 1), [{"data": "%%%"}],
                [b64(_png()), b64(b"not an image")]):
        with pytest.raises(ValueError):
            A.upload_save(str(proj), bad)
    assert len(A.upload_list(str(proj))) == 2
    # deleting: only uploads; the .gitignore and anything outside stay
    (proj / "keep.png").write_bytes(_png())
    for bad in (["keep.png"], [".glimpse/uploads/.gitignore"], ["../x.png"], [".glimpse/uploads/nope.png"]):
        with pytest.raises(ValueError):
            A.upload_delete(str(proj), bad)
    assert A.upload_delete(str(proj), [paths[0]]) == [paths[0]] and not (proj / paths[0]).exists()
    with pytest.raises(ValueError):
        A.upload_read(str(proj), paths[0])                 # gone: the chat shows it as deleted
    with pytest.raises(ValueError):
        A.upload_read(str(proj), "keep.png")               # not an upload


def test_a_message_with_images_pastes_the_paths_then_the_text(tmp_path):
    import base64
    d = _daemon(tmp_path)
    proj = tmp_path / "p"; proj.mkdir()
    s = A.Session(d, "s1", "codex", "n", str(proj), ["codex"], 80, 24)
    s.fd = 7
    wrote = []
    s.write = lambda data: wrote.append(data)
    paths = d.send_with_images(s, "what colour is this", [{"data": base64.b64encode(_png()).decode()}] * 2)
    assert len(paths) == 2
    while d.timers:                                 # the paths, then the text, then its Enter (a timer of its own)
        d.timers.sort(key=lambda x: x[0])
        d.timers.pop(0)[1]()
    real = os.path.realpath(str(proj))
    pasted = [w for w in wrote if w.startswith(b"\x1b[200~")]
    assert pasted == [b"\x1b[200~" + (real + "/" + p).encode() + b"\x1b[201~ " for p in paths]   # bracketed paste each
    assert b"what colour is this" in b"".join(wrote) and wrote[-1] == b"\r"
    assert b"".join(wrote).index(b"what colour") > b"".join(wrote).index(paths[-1].encode())      # text after the images
    # the transcript's copy of the message gets the images; the markers the CLIs add are not shown
    it = s.add_chat("user", '<image name=[Image #1] path="%s"></image>[Image #1] [Image #2]  what colour is this' % paths[0])
    assert it["text"] == "what colour is this" and it["images"] == paths and s.sent_images == []
    # codex records it twice (response item, item_completed without the markers): still one chat row
    assert A.codex_message_key("[Image #1] [Image #2] what colour is this") == A.codex_message_key("what colour is this")
    # only images, no text
    paths2 = d.send_with_images(s, "", [{"data": base64.b64encode(_png()).decode()}])
    it2 = s.add_chat("user", "[Image #1]")
    assert it2 and it2["images"] == paths2 and it2["text"] == ""
    # op text: refused for a shell, answered with the saved paths otherwise
    sent = []
    d.send = lambda c, o: sent.append(o)
    d.sessions["s1"] = s
    d.handle(None, {"op": "text", "sid": "s1", "req": 4, "text": "hi", "images": [{"data": base64.b64encode(_png()).decode()}]})
    assert sent[-1]["t"] == "ok" and len(sent[-1]["images"]) == 1
    sh = A.Session(d, "s2", "shell", "n", str(proj), [], 80, 24); sh.fd = 8; sh.write = lambda data: None
    d.sessions["s2"] = sh
    d.handle(None, {"op": "text", "sid": "s2", "req": 5, "text": "hi", "images": [{"data": base64.b64encode(_png()).decode()}]})
    assert sent[-1]["t"] == "error"


def test_system_proxy_becomes_proxy_env(monkeypatch):
    monkeypatch.setattr(A.sys, "platform", "darwin")
    env = A.system_proxy_env(lambda: SCUTIL)
    assert env["HTTPS_PROXY"] == "http://192.168.39.105:7891" and env["HTTP_PROXY"] == "http://192.168.39.105:7890"
    assert env["NO_PROXY"].split(",") == ["127.0.0.1", "localhost", "::1", ".local"]
    # SOCKS only, nothing on, junk, or not macOS: nothing
    socks = "\n".join(l for l in SCUTIL.splitlines() if "HTTP" not in l)
    assert A.system_proxy_env(lambda: socks) == {} and A.system_proxy_env(lambda: "") == {}
    assert A.system_proxy_env(lambda: SCUTIL.replace("192.168.39.105", "x y")) == {}
    monkeypatch.setattr(A.sys, "platform", "linux")
    assert A.system_proxy_env(lambda: SCUTIL) == {}


def test_official_codex_gets_the_system_proxy_and_the_relay_does_not(tmp_path, monkeypatch):
    t, off, gl = _homes(tmp_path, monkeypatch)
    off.mkdir(); gl.mkdir(parents=True)
    (gl / "config.toml").write_text(RELAY_CFG)
    for v in A.PROXY_VARS:
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(A, "system_proxy_env", lambda run=None: {"HTTPS_PROXY": "http://p:1", "HTTP_PROXY": "http://p:1"})
    s, got = _spawned(tmp_path, monkeypatch, "official")
    assert got["env"]["HTTPS_PROXY"] == "http://p:1"
    s, got = _spawned(tmp_path, monkeypatch, "glimpse")
    assert "HTTPS_PROXY" not in got["env"]
    # a proxy the user set in the environment wins
    monkeypatch.setenv("https_proxy", "http://mine:2")
    s, got = _spawned(tmp_path, monkeypatch, "official")
    assert got["env"]["https_proxy"] == "http://mine:2" and "HTTPS_PROXY" not in got["env"]


def test_models_and_memory_use_the_right_home(tmp_path, monkeypatch):
    t, off, gl = _homes(tmp_path, monkeypatch)
    seen = {}
    monkeypatch.setattr(A, "run_login_shell", lambda cmd, timeout, env_extra=None: seen.update(env=env_extra) or '{"models":[]}')
    d = _daemon(tmp_path)
    d.background = lambda fn: fn()
    d.models("codex", ["codex"], lambda r, e: None)
    assert seen["env"] == {"CODEX_HOME": str(gl)}                     # the relay's model list


def test_history_says_which_platform_a_conversation_last_ran_on(tmp_path, monkeypatch):
    t, off, gl = _homes(tmp_path, monkeypatch)
    gl.mkdir(parents=True)
    (gl / "config.toml").write_text(RELAY_CFG)
    cwd = str(tmp_path)
    _rollout_in(off, t, "app", cwd, provider="openai")
    _rollout_in(off, t, "relay", cwd, provider="relay")
    _rollout_in(off, t, "hot", cwd, provider="relay-glimpse")
    _rollout_in(off, t, "renamed", cwd, provider="OpenAI")             # the relay config redefines that name
    _rollout_in(off, t, "both-define", cwd, provider="shared")         # defined by the store's config too
    _rollout_in(gl, t, "old-copy", cwd, provider="relay")              # only the shared store is read
    off.mkdir(exist_ok=True)
    (off / "config.toml").write_text('[model_providers.shared]\nbase_url = "https://s.example"\n')
    with open(gl / "config.toml", "a") as f:
        f.write('[model_providers.OpenAI]\nbase_url = "https://r.example/v1"\n[model_providers.shared]\nbase_url = "x"\n')
    items = {it["id"]: it["home"] for it in A.codex_history(t)}
    assert items == {"app": "official", "relay": "glimpse", "hot": "glimpse", "renamed": "glimpse", "both-define": "official"}


def test_resume_keeps_the_platform_it_was_asked_for(tmp_path, monkeypatch):
    t, off, gl = _homes(tmp_path, monkeypatch)
    _rollout_in(off, t, "conv", str(tmp_path))
    d = _daemon(tmp_path)
    monkeypatch.setattr(A.Session, "spawn", lambda self, resume=False: setattr(self, "fd", 99) or setattr(self, "pid", 1))
    monkeypatch.setattr(d.sel, "register", lambda *a, **k: None, raising=False)
    s = d.create("codex", str(tmp_path), None, ["codex"], 80, 24, resume_id="conv", sid="eeeeee", codex_use="glimpse")
    o = d.create("codex", str(tmp_path), None, ["codex"], 80, 24, sid="ffffff", codex_use="official")
    claude = d.create("claude", str(tmp_path), None, ["claude"], 80, 24, sid="cccccc", codex_use="official")
    assert (s.codex_use, o.codex_use) == ("glimpse", "official") and s.codex_dir() == o.codex_dir() == str(off)
    assert s.info()["codex_home"] == "glimpse" and claude.info()["codex_home"] is None
    d.order[:] = ["eeeeee", "ffffff"]
    o.agent_session_id = "conv-2"
    d.save_state()
    saved = {r["sid"]: r["codex_home"] for r in json.loads((tmp_path / "sessions.json").read_text())["sessions"]}
    assert saved == {"eeeeee": "glimpse", "ffffff": "official"}


def test_restart_switches_the_platform_of_the_same_conversation(tmp_path, monkeypatch):
    t, off, gl = _homes(tmp_path, monkeypatch)
    d = _daemon(tmp_path)
    monkeypatch.setattr(A.Session, "spawn", lambda self, resume=False: setattr(self, "fd", 99) or setattr(self, "pid", 1))
    monkeypatch.setattr(d.sel, "register", lambda *a, **k: None, raising=False)
    s = d.create("codex", str(tmp_path), None, ["codex"], 80, 24, sid="aaaaaa", codex_use="official")
    s.agent_session_id = "conv-1"
    cl = d.create("claude", str(tmp_path), None, ["claude"], 80, 24, sid="bbbbbb")
    killed, sent = [], []
    monkeypatch.setattr(d, "kill", lambda ss: killed.append(ss.sid))
    d.send = lambda c, obj: sent.append(obj)

    def restart(sid, **kw):
        sent.clear()
        d.handle(None, dict({"op": "restart", "sid": sid, "req": 1, "resume": True}, **kw))
        return sent[-1] if sent else None

    assert restart("aaaaaa", codex_home="glimpse") is None            # answered when the new process runs
    assert s.codex_use == "glimpse" and s.codex_dir() == str(off) and killed[-1] == "aaaaaa"
    assert s.restart_req is not None and s.agent_session_id == "conv-1"
    s.restart_req = None
    restart("aaaaaa", codex_home="official")
    assert s.codex_use == "official" and s.codex_dir() == str(off) and s.agent_session_id == "conv-1"
    s.restart_req = None
    restart("aaaaaa")
    assert s.codex_use == "official"
    for sid, home in (("aaaaaa", "../../etc"), ("bbbbbb", "glimpse")):
        s.restart_req = None
        before = s.codex_use
        err = restart(sid, codex_home=home)
        assert err and err["t"] == "error", (sid, home, err)
        assert s.codex_use == before and cl.codex_use == "glimpse"


# --- the skill library's MCP server: inline code that asks the daemon, which asks the hub

def test_skills_server_is_wired_into_claude_and_codex_with_no_file_on_disk():
    d, s = _session("claude")
    X = A.Extensions(d)
    mem = A.Memory(d)
    s.d.sock_name = "@glimpse-test"
    args = A.extension_args(s, mem, X)
    entry = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]["skills"]
    # the server is the inline program (works over ssh, where the agent has no file), told socket and session
    assert entry["args"][0] == "-c" and entry["args"][1] == A.SKILLS_MCP.strip() and entry["args"][2:] == ["@glimpse-test", s.sid]
    assert "skill_server.py" not in json.dumps(entry)
    assert A.skills_claude_allow(s) == ["mcp__skills__skill_save", "mcp__skills__skill_list", "mcp__skills__skill_get"]
    _, cx = _session("codex")
    cx.d.sock_name = "@glimpse-test"
    ca = A.extension_args(cx, mem, X)
    assert any(x.startswith("mcp_servers.skills.command=") for x in ca)
    assert any(x.startswith("mcp_servers.skills.args=") for x in ca)
    assert 'mcp_servers.skills.default_tools_approval_mode="approve"' in ca
    devi = next(x for x in ca if x.startswith("developer_instructions="))
    assert "skill_save" in devi and "skill_get" in devi
    # codex gets the program as a TOML string: ASCII only, so the escaping cannot differ between parsers
    assert A.SKILLS_MCP.isascii()


def test_skills_claude_settings_allow_the_tools(tmp_path):
    argv, path = A.prepare_claude_argv(["claude"], "abc123", str(tmp_path), None, 600, A.skills_claude_allow(None))
    perms = json.load(open(path))["permissions"]["allow"]
    assert "mcp__skills__skill_save" in perms


def _skills_daemon(tmp_path):
    d = _daemon(tmp_path)
    d.sent = []
    d.send = lambda c, obj: d.sent.append((c, obj))
    d.sessions["s1"] = object()
    hub = A.Client.__new__(A.Client)
    hub.kind, hub.wbuf, hub.subs = "hub", bytearray(), set()
    mcp = A.Client.__new__(A.Client)
    mcp.kind, mcp.wbuf, mcp.subs = "cli", bytearray(), set()
    d.clients = {hub, mcp}
    return d, hub, mcp


def test_daemon_passes_a_skills_request_to_the_hub_and_the_answer_back(tmp_path):
    d, hub, mcp = _skills_daemon(tmp_path)
    broadcast = []
    d.broadcast = lambda obj: broadcast.append(obj)
    d.handle(mcp, {"op": "skills", "sid": "s1", "action": "list", "args": {}})
    assert broadcast == [{"t": "skills_req", "id": 1, "sid": "s1", "action": "list", "args": {}}] and not d.sent
    d.handle(hub, {"op": "skills_reply", "id": 1, "data": {"skills": []}})
    assert d.sent == [(mcp, {"t": "skills", "data": {"skills": []}})]
    # an error text comes back as an error; a second reply for the same id (or an unknown id) is dropped
    d.sent.clear()
    d.handle(mcp, {"op": "skills", "sid": "s1", "action": "get", "args": {"id": "x"}})
    d.handle(hub, {"op": "skills_reply", "id": 2, "error": "no such skill"})
    d.handle(hub, {"op": "skills_reply", "id": 2, "data": {}})
    d.handle(hub, {"op": "skills_reply", "id": 99, "data": {}})
    assert d.sent == [(mcp, {"t": "error", "msg": "no such skill"})]


def test_daemon_refuses_a_bad_skills_request_and_one_with_no_hub(tmp_path):
    d, hub, mcp = _skills_daemon(tmp_path)
    d.broadcast = lambda obj: pytest.fail("must not reach the hub")
    for bad in ({"sid": "nope", "action": "list", "args": {}}, {"sid": "s1", "action": "rm -rf", "args": {}},
                {"sid": "s1", "action": "list", "args": "x"}):
        d.sent.clear()
        d.handle(mcp, dict(bad, op="skills"))
        assert d.sent and d.sent[-1][1]["t"] == "error", bad
    d.clients = {mcp}                                    # no hub connected: say so at once, do not wait
    d.sent.clear()
    d.handle(mcp, {"op": "skills", "sid": "s1", "action": "list", "args": {}})
    assert d.sent[-1][1]["t"] == "error" and not d.skill_wait


def test_daemon_gives_up_on_a_skills_request_the_hub_never_answers(tmp_path):
    d, hub, mcp = _skills_daemon(tmp_path)
    d.broadcast = lambda obj: None
    d.timers = []
    d.handle(mcp, {"op": "skills", "sid": "s1", "action": "list", "args": {}})
    assert d.skill_wait
    d.run_timers(A.now() + 60)
    assert not d.skill_wait and d.sent[-1][1]["t"] == "error"


def test_skills_mcp_program_speaks_mcp_and_asks_the_daemon(tmp_path, sock_dir):
    """The real inline program against a real daemon socket, with a thread playing the hub."""
    import subprocess
    import threading
    sock = os.path.join(sock_dir, "agent.sock")
    d = A.Daemon(sock, str(tmp_path))
    d.listen()
    stop = threading.Event()

    def serve():
        while not stop.is_set():
            try:
                events = d.sel.select(timeout=0.05)
            except OSError:
                return
            for key, mask in events:
                kind, obj = key.data
                if kind == "listen":
                    cs, _ = d.lsock.accept()
                    cs.setblocking(False)
                    c = A.Client(cs)
                    d.clients.add(c)
                    d.sel.register(cs, 1, ("client", c))
                elif kind == "client":
                    try:
                        data = obj.sock.recv(65536)
                    except OSError:
                        data = b""
                    if not data:
                        d.drop(obj)
                        continue
                    obj.rbuf += data
                    while b"\n" in obj.rbuf:
                        line, obj.rbuf = obj.rbuf.split(b"\n", 1)
                        d.handle(obj, json.loads(line))

    import types
    d.sessions["s1"] = types.SimpleNamespace(pendings=[], subs=set())
    t = threading.Thread(target=serve, daemon=True)
    t.start()
    hub = A.Conn(A.connect(sock, timeout=3))
    hub.call({"op": "hello", "client": "hub"}, ("hello",))
    p = subprocess.Popen([sys.executable, "-c", A.SKILLS_MCP.strip(), sock, "s1"], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, text=True)
    try:
        def rpc(obj):
            p.stdin.write(json.dumps(obj) + "\n")
            p.stdin.flush()
            return json.loads(p.stdout.readline())
        init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        assert init["result"]["serverInfo"]["name"] == "glimpse-skills" and init["result"]["protocolVersion"] == "2025-03-26"
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        tools = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        assert [x["name"] for x in tools] == ["skill_save", "skill_list", "skill_get"]
        assert tools[0]["inputSchema"]["required"] == ["name", "content"]
        # a call goes to the hub as skills_req; the hub's reply becomes the tool's text result
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "skill_save", "arguments": {"name": "n", "content": "c"}}}) + "\n")
        p.stdin.flush()
        req = hub.recv(timeout=5)
        assert req["t"] == "skills_req" and req["action"] == "save" and req["sid"] == "s1" and req["args"] == {"name": "n", "content": "c"}
        hub.send({"op": "skills_reply", "id": req["id"], "data": {"saved": True, "id": "sk_1"}})
        res = json.loads(p.stdout.readline())["result"]
        assert res["isError"] is False and json.loads(res["content"][0]["text"]) == {"saved": True, "id": "sk_1"}
        # a hub-side error reaches the AI as an error result, and an unknown tool never reaches the hub
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
            "name": "skill_get", "arguments": {"id": "zzz"}}}) + "\n")
        p.stdin.flush()
        req = hub.recv(timeout=5)
        hub.send({"op": "skills_reply", "id": req["id"], "error": "技能不存在"})
        res = json.loads(p.stdout.readline())["result"]
        assert res["isError"] is True and "技能不存在" in res["content"][0]["text"]
        res = rpc({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "rm", "arguments": {}}})["result"]
        assert res["isError"] is True
        assert rpc({"jsonrpc": "2.0", "id": 6, "method": "nope"})["error"]["code"] == -32601
    finally:
        p.kill()
        p.wait()
        stop.set()
        t.join(2)
        hub.s.close()
        _close_daemon(d)
