"""Codex weekly quota via the documented local app-server JSON-RPC API.

Uses Codex's existing login; no credential files are read by the dashboard.
https://learn.chatgpt.com/docs/app-server#6-rate-limits-chatgpt
"""

import glob
import json
import math
import os
import selectors
import shutil
import signal
import subprocess
import threading
import time
from datetime import datetime, timezone

TTL = 120
TIMEOUT = 15
_lock = threading.Lock()
_cache = {"available": False}
_next_refresh = 0.0


def _codex_binary():
    # launchd does not inherit the interactive shell's nvm PATH.
    candidates = [os.environ.get("CODEX_BIN"), shutil.which("codex")]
    candidates += [os.path.expanduser(p) for p in (
        "~/.local/bin/codex", "/opt/homebrew/bin/codex", "/usr/local/bin/codex")]
    candidates += sorted(glob.glob(os.path.expanduser(
        "~/.nvm/versions/node/*/bin/codex")), key=os.path.getmtime, reverse=True)
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    raise RuntimeError("Codex CLI unavailable")


def _read_limits():
    binary = _codex_binary()
    env = dict(os.environ)
    env["PATH"] = os.path.dirname(binary) + os.pathsep + env.get("PATH", os.defpath)
    proc = subprocess.Popen(
        [binary, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, env=env, start_new_session=True)
    deadline = time.monotonic() + TIMEOUT
    pending = b""

    def send(message):
        proc.stdin.write((json.dumps(message) + "\n").encode())
        proc.stdin.flush()

    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)

            def response(request_id):
                nonlocal pending
                while True:
                    while b"\n" in pending:
                        line, pending = pending.split(b"\n", 1)
                        message = json.loads(line)
                        if message.get("id") == request_id:
                            if "error" in message:
                                raise RuntimeError("Codex usage request failed")
                            return message["result"]
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise TimeoutError("Codex usage request timed out")
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        raise RuntimeError("Codex app server closed")
                    pending += chunk
                    if len(pending) > 1024 * 1024:
                        raise RuntimeError("Codex response too large")

            send({"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "agent_cockpit", "version": "1.0"}}})
            response(1)
            send({"method": "initialized", "params": {}})
            send({"id": 2, "method": "account/rateLimits/read"})
            return response(2)
    finally:
        # Reap only our short-lived server and its children, never the app's.
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        proc.stdin.close()
        proc.stdout.close()


def normalize_weekly(payload):
    buckets = payload.get("rateLimitsByLimitId") or {}
    limits = buckets.get("codex") or payload.get("rateLimits") or {}
    # Weekly can be primary (Business) or secondary (other plans). Never
    # mistake a five-hour or model-specific bucket for the weekly allowance.
    if limits.get("limitId") not in (None, "codex"):
        return {"available": False}
    for key in ("primary", "secondary"):
        window = limits.get(key) or {}
        if window.get("windowDurationMins") != 7 * 24 * 60:
            continue
        pct, reset = window.get("usedPercent"), window.get("resetsAt")
        if (isinstance(pct, bool) or not isinstance(pct, (int, float))
                or not math.isfinite(pct) or not 0 <= pct <= 100
                or isinstance(reset, bool) or not isinstance(reset, (int, float))
                or not math.isfinite(reset)):
            continue
        return {"available": True, "weekly": {
            "pct": pct,
            "resets_at": datetime.fromtimestamp(reset, timezone.utc).isoformat()},
            "stale": False}
    return {"available": False}


def account_usage():
    """Single refresh per two minutes; explicitly mark last-good data stale."""
    global _cache, _next_refresh
    with _lock:
        now = time.monotonic()
        if now < _next_refresh:
            return dict(_cache)
        try:
            data = normalize_weekly(_read_limits())
            data["updated_at"] = datetime.now(timezone.utc).isoformat()
            _cache = data
        except Exception:
            _cache = dict(_cache, stale=True)
            # A previous week's percentage must not masquerade as this week.
            reset = (_cache.get("weekly") or {}).get("resets_at")
            if reset and datetime.fromisoformat(reset).timestamp() <= time.time():
                _cache = {"available": False, "stale": True}
        _next_refresh = time.monotonic() + TTL
        return dict(_cache)
