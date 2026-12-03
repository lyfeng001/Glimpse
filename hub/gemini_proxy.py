"""Anthropic ↔ Gemini OpenAI-compatible protocol proxy.

Runs as a lightweight asyncio HTTP server on a loopback port chosen at startup.
Claude Code sends Anthropic /v1/messages requests here; this proxy translates
them to Gemini's OpenAI-compatible format, forwards them, and translates the
responses back.  Every completed response has its usage fields written to a local
accounting file so the hub can display 5-hour and 7-day usage windows without a
remote quota API.

Usage (from the hub, one proxy per key name):

    proxy = GeminiProxy(key_name, gemini_api_key, out_proxy="http://127.0.0.1:7890")
    await proxy.start()       # binds to 127.0.0.1:<free port>
    base_url = proxy.base_url  # "http://127.0.0.1:<port>"
    ...
    await proxy.stop()
"""
import asyncio
import json
import logging
import os
import time
from urllib.parse import urlencode

import aiohttp
from aiohttp import web

log = logging.getLogger(__name__)

GEMINI_OAI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"

# Anthropic model name → Gemini model name
MODEL_MAP = {
    "claude-opus-5-5":                           "gemini-4-hydrogen",
    "global.anthropic.claude-opus-5-5":          "gemini-4-hydrogen",
    "global.anthropic.claude-opus-5-5[1m]":      "gemini-4-hydrogen",
    "gemini-4-hydrogen":                         "gemini-4-hydrogen",
    "gemini-4-hydrogen[1m]":                     "gemini-4-hydrogen",
    "claude-sonnet-5-5":                         "gemini-4-neon",
    "global.anthropic.claude-sonnet-5-5":        "gemini-4-neon",
    "global.anthropic.claude-sonnet-5-5[1m]":    "gemini-4-neon",
    "gemini-4-neon":                             "gemini-4-neon",
    "gemini-4-neon[1m]":                         "gemini-4-neon",
    "gemini-4-argon":                            "gemini-4-argon",
    "gemini-4-argon[1m]":                        "gemini-4-argon",
    "gemini-4-carbon":                           "gemini-4-carbon",
    "gemini-4-carbon[1m]":                      "gemini-4-carbon",
    "gemini-3.1-pro-preview":                   "gemini-3.1-pro-preview",
    "gemini-3.1-pro-preview[1m]":                "gemini-3.1-pro-preview",
    "claude-haiku-5-5":                          "gemini-3.5-flash",
    "global.anthropic.claude-haiku-5-5":         "gemini-3.5-flash",
    "gemini-3.5-flash":                          "gemini-3.5-flash",
    "gemini-3.5-flash[1m]":                      "gemini-3.5-flash",
    "gemini-2.5-flash":                          "gemini-3.5-flash",
    "gemini-2.5-flash[1m]":                      "gemini-3.5-flash",
    "claude-fable-5-1":                          "gemini-4-neon",
}
DEFAULT_GEMINI_MODEL = "gemini-4-neon"


def _gemini_model(anthropic_model: str) -> str:
    """Map any Claude/Gemini model name to a real Gemini model id.
    Strips trailing qualifiers like [1m] before lookup so funcloud-suffixed ids work."""
    name = (anthropic_model or "").strip()
    # direct hit first (includes [1m] variants)
    if name in MODEL_MAP:
        return MODEL_MAP[name]
    # strip trailing bracket qualifiers e.g. [1m], [32k]
    import re as _re
    base = _re.sub(r'\[[^\]]*\]$', '', name).strip()
    return MODEL_MAP.get(base, DEFAULT_GEMINI_MODEL)


def _anthropic_to_oai_messages(messages: list) -> list:
    """Convert Anthropic messages array to OpenAI messages array."""
    out = []
    for m in messages or []:
        role = m.get("role", "user")
        content = m.get("content")
        if isinstance(content, str):
            out.append({"role": role, "content": content})
        elif isinstance(content, list):
            # Flatten content blocks to text (tool results become user text for now)
            parts = []
            for block in content:
                btype = block.get("type", "")
                if btype == "text":
                    parts.append(block.get("text", ""))
                elif btype == "tool_result":
                    inner = block.get("content") or ""
                    if isinstance(inner, list):
                        inner = " ".join(b.get("text", "") for b in inner if isinstance(b, dict))
                    parts.append(str(inner))
                elif btype == "tool_use":
                    parts.append("[tool_use: %s]" % block.get("name", ""))
            out.append({"role": role, "content": "\n".join(parts)})
        else:
            out.append({"role": role, "content": str(content or "")})
    return out


def _build_oai_request(anthropic_body: dict) -> dict:
    model = _gemini_model(anthropic_body.get("model", ""))
    messages = []
    system = anthropic_body.get("system")
    if system:
        if isinstance(system, list):
            system = "\n".join(b.get("text", "") for b in system if isinstance(b, dict))
        messages.append({"role": "system", "content": str(system)})
    messages.extend(_anthropic_to_oai_messages(anthropic_body.get("messages") or []))
    req = {"model": model, "messages": messages}
    if anthropic_body.get("max_tokens"):
        req["max_tokens"] = int(anthropic_body["max_tokens"])
    if anthropic_body.get("temperature") is not None:
        req["temperature"] = float(anthropic_body["temperature"])
    if anthropic_body.get("stream"):
        req["stream"] = True
    return req


def _oai_to_anthropic_response(oai: dict, model: str) -> dict:
    """Convert a complete OpenAI response to Anthropic response format."""
    choice = (oai.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    text = msg.get("content") or ""
    usage = oai.get("usage") or {}
    return {
        "id": oai.get("id", "msg_gemini"),
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": _map_stop_reason(choice.get("finish_reason")),
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage.get("prompt_tokens", 0),
            "output_tokens": usage.get("completion_tokens", 0),
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
        },
    }


def _map_stop_reason(finish_reason: str | None) -> str:
    mapping = {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use"}
    return mapping.get(finish_reason or "", "end_turn")


class GeminiProxy:
    """One proxy instance per Gemini key.  Manages its own aiohttp server and session.

    Port assignment: each key gets a stable port derived from its name so that hub
    restarts don't invalidate the ANTHROPIC_BASE_URL written into session settings files.
    Port range 49200–49299 (loopback only, well outside ephemeral range on macOS/Linux).
    """

    # Stable port range for Gemini proxies (loopback only)
    _PORT_BASE = 49200
    _PORT_RANGE = 100
    _used_ports: set[int] = set()

    @staticmethod
    def stable_port(key_name: str) -> int:
        """Return a stable loopback port for this key (deterministic hash, no collision
        within a small fleet of keys)."""
        import hashlib
        h = int(hashlib.md5(key_name.encode()).hexdigest(), 16)
        base = GeminiProxy._PORT_BASE
        rng = GeminiProxy._PORT_RANGE
        for offset in range(rng):
            port = base + (h + offset) % rng
            if port not in GeminiProxy._used_ports:
                GeminiProxy._used_ports.add(port)
                return port
        return base + h % rng  # fallback: allow collision

    def __init__(self, key_name: str, api_key: str, sdir: str, out_proxy: str | None = None, auth: str = "apikey"):
        self.key_name = key_name
        self.api_key = api_key
        self.sdir = sdir
        self.out_proxy = out_proxy
        self.auth = auth   # "apikey" | "oauth"
        self._runner: web.AppRunner | None = None
        self._session: aiohttp.ClientSession | None = None
        self.port: int = self.stable_port(key_name)

    @property
    def base_url(self) -> str:
        return "http://127.0.0.1:%d" % self.port

    async def start(self):
        connector = aiohttp.TCPConnector()
        self._session = aiohttp.ClientSession(connector=connector)
        app = web.Application()
        app.router.add_post("/v1/messages", self._handle_messages)
        app.router.add_get("/v1/models", self._handle_models)
        # catch-all: log any other path Claude Code asks for (count_tokens etc.)
        app.router.add_route("*", "/{tail:.*}", self._handle_other)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", self.port)
        await site.start()
        # port is already set from stable_port(); verify it matched
        sock = site._server.sockets[0]  # type: ignore[union-attr]
        actual = sock.getsockname()[1]
        if actual != self.port:
            self.port = actual  # shouldn't happen, but keep in sync
        log.info("gemini_proxy[%s] listening on %s", self.key_name, self.base_url)

    async def stop(self):
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        if self._session:
            await self._session.close()
            self._session = None

    # --- request handlers -------------------------------------------------

    async def _handle_other(self, request: web.Request) -> web.Response:
        """Log any unexpected paths Claude Code requests so we can find validation endpoints."""
        body = {}
        try:
            body = await request.json()
        except Exception:
            pass
        log.info("gemini_proxy[%s]: %s %s body=%s",
                 self.key_name, request.method, request.path, str(body)[:200])
        return web.json_response({"error": {"type": "not_found", "message": "not found"}}, status=404)

    async def _handle_models(self, request: web.Request) -> web.Response:
        """Return models list: both Gemini model ids and their Anthropic aliases so Claude Code
        can validate the --model flag regardless of which name the user picks."""
        log.info("gemini_proxy[%s]: GET /v1/models", self.key_name)
        ids = set(MODEL_MAP.keys()) | set(MODEL_MAP.values()) | {DEFAULT_GEMINI_MODEL}
        return web.json_response({"data": [
            {"id": mid, "object": "model"} for mid in sorted(ids)
        ]})

    async def _handle_messages(self, request: web.Request) -> web.StreamResponse | web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.Response(status=400, text="bad json")

        oai_req = _build_oai_request(body)
        is_stream = bool(body.get("stream"))
        gemini_model = oai_req["model"]
        log.info("gemini_proxy[%s]: messages model=%s -> %s (stream=%s)",
                 self.key_name, body.get("model"), gemini_model, is_stream)

        url = GEMINI_OAI_BASE + "/chat/completions"
        headers = {
            "Authorization": "Bearer " + self.api_key,
            "Content-Type": "application/json",
        }
        kwargs: dict = {}
        if self.out_proxy:
            kwargs["proxy"] = self.out_proxy

        try:
            async with self._session.post(url, json=oai_req, headers=headers,  # type: ignore[union-attr]
                                           timeout=aiohttp.ClientTimeout(total=120),
                                           **kwargs) as resp:
                if resp.status >= 400:
                    err_body = await resp.text()
                    # Map Gemini 429 → Anthropic overload error
                    if resp.status == 429:
                        self._record_rate_limit(gemini_model)
                        err = {"type": "error", "error": {"type": "overload_error",
                               "message": "Rate limit reached: " + err_body[:200]}}
                        return web.Response(status=529, content_type="application/json",
                                            body=json.dumps(err))
                    return web.Response(status=resp.status, text=err_body)

                if is_stream:
                    return await self._stream_response(resp, gemini_model)
                else:
                    oai_resp = await resp.json(content_type=None)
                    self._record_usage(gemini_model, oai_resp.get("usage") or {})
                    ant_resp = _oai_to_anthropic_response(oai_resp, gemini_model)
                    return web.json_response(ant_resp)

        except aiohttp.ClientError as e:
            err = {"type": "error", "error": {"type": "api_error", "message": str(e)}}
            return web.Response(status=503, content_type="application/json",
                                body=json.dumps(err))

    async def _stream_response(self, resp: aiohttp.ClientResponse,
                                gemini_model: str) -> web.StreamResponse:
        """Translate OpenAI SSE stream to Anthropic SSE stream."""
        sr = web.StreamResponse(headers={"Content-Type": "text/event-stream",
                                         "Cache-Control": "no-cache"})
        await sr.prepare(resp.request_info.real_url.origin().with_path("/"))  # type: ignore[arg-type]

        msg_id = "msg_gemini_stream"
        # Send message_start
        await _sse(sr, "message_start", {"type": "message_start", "message": {
            "id": msg_id, "type": "message", "role": "assistant", "model": gemini_model,
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0}}})
        await _sse(sr, "content_block_start",
                   {"type": "content_block_start", "index": 0,
                    "content_block": {"type": "text", "text": ""}})
        await _sse(sr, "ping", {"type": "ping"})

        total_in = total_out = 0
        async for raw in resp.content:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data: "):
                continue
            data = line[6:]
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            choice = (chunk.get("choices") or [{}])[0]
            delta = choice.get("delta") or {}
            text_piece = delta.get("content") or ""
            if text_piece:
                await _sse(sr, "content_block_delta",
                           {"type": "content_block_delta", "index": 0,
                            "delta": {"type": "text_delta", "text": text_piece}})
            usage = chunk.get("usage") or {}
            total_in = usage.get("prompt_tokens", total_in)
            total_out = usage.get("completion_tokens", total_out)
            finish = choice.get("finish_reason")
            if finish:
                stop_reason = _map_stop_reason(finish)
                await _sse(sr, "content_block_stop",
                           {"type": "content_block_stop", "index": 0})
                await _sse(sr, "message_delta",
                           {"type": "message_delta",
                            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                            "usage": {"output_tokens": total_out}})
                await _sse(sr, "message_stop", {"type": "message_stop"})

        self._record_usage(gemini_model, {"prompt_tokens": total_in, "completion_tokens": total_out})
        await sr.write_eof()
        return sr

    # --- accounting -------------------------------------------------------

    def _usage_path(self) -> str:
        return os.path.join(self.sdir, "gemini_usage_%s.jsonl" % self.key_name)

    def _record_usage(self, model: str, usage: dict):
        entry = json.dumps({"ts": time.time(), "model": model,
                            "in": int(usage.get("prompt_tokens", 0)),
                            "out": int(usage.get("completion_tokens", 0))})
        self._append_usage(entry)

    def _record_rate_limit(self, model: str):
        entry = json.dumps({"ts": time.time(), "model": model, "rate_limited": True})
        self._append_usage(entry)

    def _append_usage(self, line: str):
        path = self._usage_path()
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as e:
            log.warning("gemini_proxy: cannot write usage: %s", e)


async def _sse(sr: web.StreamResponse, event: str, data: dict):
    payload = ("event: %s\ndata: %s\n\n" % (event, json.dumps(data, ensure_ascii=False)))
    await sr.write(payload.encode("utf-8"))


# ---------------------------------------------------------------------------
# Usage accounting reader (called by hub/server.py)
# ---------------------------------------------------------------------------

def read_gemini_usage(sdir: str, key_name: str) -> dict:
    """Read the local accounting jsonl and return a usage dict compatible with
    fetch_key_usage() output: {ts, windows:[{window_sec, used, limit, percent}],
    today_tokens, today_requests}."""
    path = os.path.join(sdir, "gemini_usage_%s.jsonl" % key_name)
    now = time.time()
    rows: list[dict] = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    except FileNotFoundError:
        return {"ts": now, "windows": [], "today_tokens": 0, "today_requests": 0, "total_cost": 0.0}

    DAY_START = now - (now % 86400)   # midnight UTC
    day_tokens = day_requests = day_limited = 0
    windows_data: dict[int, dict] = {}  # window_sec → {tokens, requests, rate_limited}
    for window_sec in (18000, 604800):
        windows_data[window_sec] = {"tokens": 0, "requests": 0, "rate_limited": False}

    for row in rows:
        ts = row.get("ts", 0)
        if not isinstance(ts, (int, float)):
            continue
        for window_sec, wd in windows_data.items():
            if now - ts <= window_sec:
                if row.get("rate_limited"):
                    wd["rate_limited"] = True
                else:
                    wd["tokens"] += int(row.get("in", 0)) + int(row.get("out", 0))
                    wd["requests"] += 1
        if ts >= DAY_START:
            if row.get("rate_limited"):
                day_limited += 1
            else:
                day_tokens += int(row.get("in", 0)) + int(row.get("out", 0))
                day_requests += 1

    out_windows = []
    for window_sec, wd in windows_data.items():
        label = "5h" if window_sec == 18000 else "7d"
        entry: dict = {"window_sec": window_sec, "used": wd["tokens"],
                       "limit": None, "percent": None,
                       "label": label, "rate_limited": wd["rate_limited"]}
        out_windows.append(entry)

    return {
        "ts": now,
        "windows": out_windows,
        "today_tokens": day_tokens,
        "today_requests": day_requests,
        "today_cost": 0.0,
        "total_cost": 0.0,
        "gemini": True,          # tells the front-end this key has no limit ceiling
    }


# ---------------------------------------------------------------------------
# OAuth quota reader (Gemini CLI / Antigravity path)
# ---------------------------------------------------------------------------

QUOTA_URL = "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary"
TOKEN_URL = "https://oauth2.googleapis.com/token"
GEMINI_CREDS_PATH = os.path.expanduser("~/.gemini/oauth_creds.json")


async def fetch_gemini_oauth_usage(session: aiohttp.ClientSession,
                                   out_proxy: str | None = None) -> dict:
    """Query the Gemini CLI quota endpoint using the OAuth token stored by the
    Gemini CLI.  Returns the same dict shape as read_gemini_usage()."""
    now = time.time()
    empty = {"ts": now, "windows": [], "today_tokens": 0, "today_requests": 0,
             "total_cost": 0.0, "gemini": True}
    creds = _load_gemini_creds()
    if not creds:
        return dict(empty, error="Gemini OAuth 凭证未找到（~/.gemini/oauth_creds.json）", transient=False)

    token = creds.get("access_token") or ""
    expires_at = float(creds.get("expiry_date") or creds.get("expires_at") or 0)
    if expires_at and now > expires_at - 60:
        token = await _refresh_gemini_token(session, creds, out_proxy)
        if not token:
            return dict(empty, error="Gemini OAuth token 刷新失败", transient=True)

    headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "User-Agent": "antigravity/cli/2.24.0 darwin/arm64",
    }
    kwargs: dict = {}
    if out_proxy:
        kwargs["proxy"] = out_proxy
    try:
        async with session.post(QUOTA_URL, json={"project": "cloudaicompanionProject_id"},
                                headers=headers,
                                timeout=aiohttp.ClientTimeout(total=20),
                                **kwargs) as resp:
            if resp.status >= 400:
                msg = await resp.text()
                return dict(empty, error="quota API: HTTP %d %s" % (resp.status, msg[:80]),
                            transient=resp.status >= 500)
            data = await resp.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        return dict(empty, error=str(e)[:80], transient=True)

    windows = []
    for group in data.get("groups") or []:
        for bucket in group.get("buckets") or []:
            remaining = bucket.get("remainingFraction")
            window_label = str(bucket.get("window") or "")
            reset_iso = bucket.get("resetTime") or ""
            window_sec = _window_label_to_sec(window_label)
            if remaining is None:
                continue
            used_pct = round((1.0 - float(remaining)) * 100, 1)
            entry = {
                "window_sec": window_sec,
                "used": None,          # no token count from OAuth path
                "limit": None,
                "percent": used_pct,
                "label": window_label,
                "display_name": bucket.get("displayName") or "",
                "reset_at": _iso_to_ts(reset_iso),
                "rate_limited": used_pct >= 100.0,
            }
            windows.append(entry)

    return {"ts": now, "windows": windows, "today_tokens": 0, "today_requests": 0,
            "total_cost": 0.0, "gemini": True, "oauth": True}


def _load_gemini_creds() -> dict | None:
    try:
        with open(GEMINI_CREDS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        pass
    # Also try ~/.config/gcloud/application_default_credentials.json
    alt = os.path.expanduser("~/.config/gcloud/application_default_credentials.json")
    try:
        with open(alt, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


async def _refresh_gemini_token(session: aiohttp.ClientSession, creds: dict,
                                 out_proxy: str | None) -> str:
    refresh_token = creds.get("refresh_token")
    client_id = creds.get("client_id")
    client_secret = creds.get("client_secret")
    if not (refresh_token and client_id and client_secret):
        return ""
    kwargs: dict = {}
    if out_proxy:
        kwargs["proxy"] = out_proxy
    try:
        async with session.post(TOKEN_URL, data={
                "grant_type": "refresh_token", "refresh_token": refresh_token,
                "client_id": client_id, "client_secret": client_secret},
                timeout=aiohttp.ClientTimeout(total=15), **kwargs) as resp:
            if resp.status != 200:
                return ""
            j = await resp.json(content_type=None)
            token = j.get("access_token") or ""
            if token:
                # Persist refreshed token
                creds["access_token"] = token
                creds["expiry_date"] = time.time() + int(j.get("expires_in", 3600))
                try:
                    tmp = GEMINI_CREDS_PATH + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(creds, f)
                    os.replace(tmp, GEMINI_CREDS_PATH)
                except OSError:
                    pass
            return token
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return ""


def _window_label_to_sec(label: str) -> int:
    label = label.lower().strip()
    if "weekly" in label or "week" in label or "7d" in label:
        return 604800
    if "5h" in label or "5 h" in label:
        return 18000
    if "daily" in label or "1d" in label or "day" in label:
        return 86400
    # Try to parse e.g. "24h"
    import re as _re
    m = _re.match(r"(\d+)\s*h", label)
    if m:
        return int(m.group(1)) * 3600
    return 86400   # fallback


def _iso_to_ts(iso: str) -> float:
    if not iso:
        return 0.0
    import datetime as _dt
    try:
        return _dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return 0.0
