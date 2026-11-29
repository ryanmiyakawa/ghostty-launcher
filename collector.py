#!/usr/bin/env python3
"""
Agent status collector — one per machine, binds 127.0.0.1 only.

Claude Code hooks POST session-state updates here (see agent-status-emit.py).
The cockpit (laptop) reads GET /status, either directly (local machine) or
through an SSH tunnel (remote machines). Nothing is ever exposed publicly.

State is in-memory: session_id -> latest status. Sessions age out on SessionEnd
or after a long silence. Restarting the service simply starts empty; the next
hook from any live session repopulates it within one tool call.
"""

import json
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "127.0.0.1"
PORT = int(os.environ.get("AGENT_COLLECTOR_PORT", "8458"))
# Label for this machine in the cockpit. Override on generic VPS hostnames.
MACHINE = os.environ.get("AGENT_COCKPIT_MACHINE") or socket.gethostname()

# A session in an active state that hasn't emitted in this many seconds gets
# reclassified as "stale". Claude Code hooks are event-driven with NO heartbeat:
# a single long tool call (build, test suite, long bash, subagent Task) fires
# PreToolUse then stays silent until PostToolUse, and long thinking/generation
# between tools is silent too. Gaps of many seconds are normal for a session
# that is genuinely working, so this threshold is deliberately generous (10 min)
# — "stale" should mean a genuinely abandoned/crashed session (SSH dropped, host
# died), not one that's merely quiet for a moment while running a long tool.
# Idle sessions legitimately stay quiet, so staleness only applies to active states.
STALE_AFTER = float(os.environ.get("AGENT_STALE_AFTER", "600"))
ACTIVE_STATES = {"working", "starting"}

# Persist the live roster to disk so a service restart (deploy, reboot) doesn't
# blank the cockpit until every session happens to emit again. Idle sessions
# waiting on you would otherwise vanish for minutes.
STATE_FILE = os.environ.get("AGENT_COLLECTOR_STATE") or f"/tmp/agent-collector-{PORT}.json"

_lock = threading.Lock()
_sessions = {}  # session_id -> dict


def _save_locked():
    """Write the roster to disk. Caller holds _lock."""
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_sessions, f)
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def load_state():
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    if isinstance(data, dict):
        with _lock:
            _sessions.update(data)


def _now():
    return time.time()


def ingest(payload):
    sid = payload.get("session_id")
    if not sid:
        return
    state = payload.get("state", "unknown")
    with _lock:
        if state == "ended":
            _sessions.pop(sid, None)
            _save_locked()
            return
        prev = _sessions.get(sid, {})
        _sessions[sid] = {
            "session_id": sid,
            "machine": MACHINE,
            "project": payload.get("project") or prev.get("project") or "?",
            "cwd": payload.get("cwd") or prev.get("cwd") or "",
            "state": state,
            "event": payload.get("event", ""),
            "detail": payload.get("detail", ""),
            # First prompt wins — a stable name for the conversation.
            "title": prev.get("title") or payload.get("title", ""),
            # Latest prompt wins — the thing you most recently asked for.
            "last_prompt": payload.get("last_prompt") or prev.get("last_prompt", ""),
            # Latest "what Claude just said" snippet (changes as work progresses).
            "activity": payload.get("activity") or prev.get("activity", ""),
            # Context size + model, derived from the transcript's usage block.
            "context_tokens": payload.get("context_tokens", prev.get("context_tokens", 0)),
            "model": payload.get("model") or prev.get("model", ""),
            # Claude Code's AI task summary (= its live window-retitle text) —
            # used as a focus-match candidate for unstamped windows.
            "title_hint": payload.get("title_hint") or prev.get("title_hint", ""),
            # Live subagent count (best-effort).
            "subagents": payload.get("subagents", prev.get("subagents", 0)),
            # Permission mode (plan / acceptEdits / bypassPermissions / default),
            # latest-wins with fallback to the last known value.
            "permission_mode": payload.get("permission_mode") or prev.get("permission_mode", ""),
            # Explicit window identity, if the emitter had it.
            "window_name": payload.get("window_name") or prev.get("window_name", ""),
            "window_color": payload.get("window_color") or prev.get("window_color", ""),
            # Process identity for deterministic window focus: the Claude pid,
            # its controlling tty and the owning Ghostty (per-window) process.
            # Present-but-empty in a payload means "none" (e.g. a session
            # resumed outside Ghostty), so only fall back when the key is absent.
            "claude_pid": payload["claude_pid"] if "claude_pid" in payload else prev.get("claude_pid", 0),
            "ghostty_pid": payload["ghostty_pid"] if "ghostty_pid" in payload else prev.get("ghostty_pid", 0),
            "tty": payload["tty"] if "tty" in payload else prev.get("tty", ""),
            "first_seen": prev.get("first_seen", _now()),
            "last_seen": _now(),
        }
        _save_locked()


def snapshot():
    now = _now()
    out = []
    with _lock:
        for s in _sessions.values():
            c = dict(s)
            age = now - c["last_seen"]
            c["age"] = age
            if c["state"] in ACTIVE_STATES and age > STALE_AFTER:
                c["state"] = "stale"
            out.append(c)
    return out


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, status=200):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/status":
            self._json({"machine": MACHINE, "sessions": snapshot()})
        elif self.path == "/health":
            self._json({"ok": True, "machine": MACHINE})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        if self.path != "/ingest":
            self._json({"error": "not found"}, 404)
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(n).decode() or "{}")
            ingest(payload)
            self._json({"ok": True})
        except Exception as e:
            self._json({"error": str(e)}, 400)


def main():
    load_state()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"agent-collector [{MACHINE}] on http://{HOST}:{PORT}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    main()
