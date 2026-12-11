"""Todos: simple task list stored in data/todos.json.

Pure functions — no I/O here; the Hub calls these and handles persistence.

A todo item:
  {
    "id":         "abc12345",        # 8 hex chars
    "title":      "完成实验报告",
    "done":       false,
    "hidden":     false,             # hide from default view when done
    "session":    "7f087a",          # sid, or null for unattached
    "created_at": 1234567890.0,
    "done_at":    null,              # timestamp set when done=True
    "note":       ""
  }
"""
import re
import secrets
import time

ID_RE = re.compile(r'^[0-9a-f]{8}$')
TITLE_MAX = 300


def new_id():
    return secrets.token_hex(4)


def check(item):
    """Validate and return a normalised copy of a todo dict. Raises ValueError on bad input."""
    if not isinstance(item, dict):
        raise ValueError("todo must be a dict")
    title = str(item.get("title") or "").strip()
    if not title:
        raise ValueError("title is required")
    if len(title) > TITLE_MAX:
        title = title[:TITLE_MAX]
    tid = item.get("id")
    if tid and not ID_RE.match(str(tid)):
        raise ValueError("invalid id")
    done = bool(item.get("done"))
    done_at = None
    if done:
        # an edit keeps the original finish time; only a todo marked done right now gets "now"
        done_at = float(item["done_at"]) if isinstance(item.get("done_at"), (int, float)) else time.time()
    return {
        "id":         str(tid) if tid else new_id(),
        "title":      title,
        "done":       done,
        "hidden":     bool(item.get("hidden")),
        "session":    str(item["session"]) if isinstance(item.get("session"), str) else None,
        "created_at": float(item["created_at"]) if isinstance(item.get("created_at"), (int, float)) else time.time(),
        "done_at":    done_at,
        "note":       str(item.get("note") or "")[:1000],
    }
