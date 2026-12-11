"""Skills: reusable prompt snippets the user can inject into a session on demand.

Pure functions — no I/O here; the Hub calls these and handles persistence.

A skill:
  {
    "id":         "sk_abc123",       # new_id() form
    "name":       "RoboTwin 实验规范",
    "content":    "请按以下规范记录实验...",
    "scope":      "global",          # "global" | "session"
    "session":    null,              # sid when scope == "session"
    "visible_to": ["claude", "codex"],
    "created_at": 1234567890.0,
    "updated_at": 1234567890.0
  }

Skills are never auto-loaded into a session: the user picks one from the list
and it is typed into the session as a prompt (or read on demand via skill_get).
"""
import secrets
import time

NAME_MAX = 80
CONTENT_MAX = 20_000
KINDS = ("claude", "codex", "gemini")


def new_id():
    return "sk_" + secrets.token_hex(6)


def check(item, existing_ids=()):
    """Validate and return a normalised copy. Raises ValueError on bad input."""
    if not isinstance(item, dict):
        raise ValueError("skill must be a dict")
    name = str(item.get("name") or "").strip()
    if not name:
        raise ValueError("name is required")
    if len(name) > NAME_MAX:
        name = name[:NAME_MAX]
    content = str(item.get("content") or "")
    if len(content) > CONTENT_MAX:
        content = content[:CONTENT_MAX]
    scope = item.get("scope") or "global"
    if scope not in ("global", "session"):
        raise ValueError("scope must be global or session")
    session = None
    if scope == "session":
        session = str(item.get("session") or "").strip() or None
        if not session:
            raise ValueError("a session scope needs the session id")
    visible = item.get("visible_to")
    if not isinstance(visible, list):
        visible = list(KINDS)
    visible = [k for k in visible if k in KINDS] or list(KINDS)
    sid = item.get("id")
    now = time.time()
    return {
        "id":         str(sid) if sid else new_id(),
        "name":       name,
        "content":    content,
        "scope":      scope,
        "session":    session,
        "visible_to": visible,
        "created_at": float(item["created_at"]) if isinstance(item.get("created_at"), (int, float)) else now,
        "updated_at": now,
    }
