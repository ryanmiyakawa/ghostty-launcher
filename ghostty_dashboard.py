#!/usr/bin/env python3
"""
Ghostty Terminal Launcher Dashboard - Web UI
A browser-based launcher with configuration and color picker.
"""

import atexit
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import parse_qs, quote, urlparse

# Under launchd (KeepAlive agent, `launchctl kickstart`) PATH is only
# /usr/bin:/bin:/usr/sbin:/sbin. Ghostty windows inherit it, so `-e mosh ...`
# can't find Homebrew's mosh and the window closes instantly (Minerva cards
# "don't open"). Put the Homebrew/local bin dirs on PATH for every child.
_path = os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin").split(":")
for _d in ("/usr/local/bin", "/opt/homebrew/bin", os.path.expanduser("~/.local/bin")):
    if _d not in _path:
        _path.insert(0, _d)
os.environ["PATH"] = ":".join(_path)
del _path

# Git-history "storybook" (Phase 1: raw commit timelines, no AI). Kept in its
# own module so this file stays manageable; see storybook.py.
import storybook
import codex_usage

CONFIG_PATH = os.path.expanduser("~/.claude/ghostty_dashboard_config.json")
PORT = 8457

# Bump this whenever the icon ART changes. It's appended as ?v=<n> to every icon
# URL (manifest + HTML). Chrome only re-downloads a PWA icon when its URL
# changes — swapping the bytes at the same URL is invisible to it — so a version
# bump is what actually pushes a new icon to an already-installed PWA. Injected
# into both HTML templates via the __ICON_V__ placeholder.
ICON_VERSION = "2"

# Static assets (PWA icons) live next to this script in the repo. realpath()
# resolves the ~/.claude symlink back to the checkout so the icons are found
# regardless of how the launcher is invoked.
ASSETS_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)), "assets")

# Web app manifest — makes the dashboard installable as a standalone macOS
# app (Chrome "Install" / Safari "Add to Dock"). background_color matches the
# page's near-black base; theme_color is the synthwave cyan accent.
WEB_MANIFEST = {
    "name": "Agent Cockpit",
    "short_name": "Cockpit",
    "description": "Live multi-session Claude agent status cockpit.",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "background_color": "#06040c",
    "theme_color": "#00e1ff",
    "icons": [
        {"src": f"/icon-192.png?v={ICON_VERSION}", "sizes": "192x192",
         "type": "image/png", "purpose": "any"},
        {"src": f"/icon-512.png?v={ICON_VERSION}", "sizes": "512x512",
         "type": "image/png", "purpose": "any"},
        {"src": f"/apple-touch-icon.png?v={ICON_VERSION}", "sizes": "180x180",
         "type": "image/png"},
    ],
}

STATUS_REPO = os.path.expanduser("~/project-status")
STATUS_JSON = os.path.join(STATUS_REPO, "status.json")

# ---- Cockpit: live agent status aggregation ----------------------------------
# The Cockpit tab shows every running Claude Code session across all machines.
# Each machine runs a localhost-only collector (collector.py, :8458). This
# dashboard reads the local one directly and every remote one through an SSH
# tunnel it maintains itself (hosts from agent-cockpit-hosts.json). See README.
LOCAL_COLLECTOR = int(os.environ.get("AGENT_COLLECTOR_PORT", "8458"))
HOSTS_PATH = os.path.expanduser("~/.claude/agent-cockpit-hosts.json")
# User-editable per-session labels + manual card order, persisted on the Mac.
COCKPIT_UI_PATH = os.path.expanduser("~/.claude/agent-cockpit-ui.json")

_tunnel_state = {}          # name -> {"up": bool, "error": str, "since": float}
_tstate_lock = threading.Lock()
_ui_lock = threading.Lock()


def load_cockpit_ui():
    try:
        with open(COCKPIT_UI_PATH) as f:
            ui = json.load(f)
    except (IOError, json.JSONDecodeError):
        ui = {}
    ui.setdefault("labels", {})     # session_id -> custom note label
    ui.setdefault("order", [])      # session_id[] manual ordering
    ui.setdefault("identity", {})   # directory -> {name, color} window identity override
    ui.setdefault("tunnels", {})    # host name -> {"enabled": true}; absent = OFF
    return ui


def tunnel_enabled(ui, name):
    """Tunnels are OPT-IN (greenlight model): no persistent ssh to a host until
    the user explicitly enables it. An absent entry means paused."""
    ent = (ui.get("tunnels") or {}).get(name)
    return isinstance(ent, dict) and ent.get("enabled") is True


def _is_hex_color(s):
    return isinstance(s, str) and len(s) == 7 and s[0] == "#" and \
        all(c in "0123456789abcdefABCDEF" for c in s[1:])


def update_cockpit_ui(patch):
    """Merge a partial UI update (labels / order / identity) and persist it."""
    with _ui_lock:
        ui = load_cockpit_ui()
        if "label" in patch:
            sid = patch.get("session_id", "")
            text = (patch.get("label") or "").strip()[:80]
            if sid:
                if text:
                    ui["labels"][sid] = text
                else:
                    ui["labels"].pop(sid, None)
        if "order" in patch and isinstance(patch["order"], list):
            ui["order"] = [s for s in patch["order"] if isinstance(s, str)]
        if "tunnel" in patch and isinstance(patch["tunnel"], dict):
            # Per-host tunnel greenlight, persisted across dashboard restarts.
            # Opt-in: enabling writes {"enabled": true}; disabling removes the
            # entry (absent = off, the default).
            name = (patch["tunnel"].get("name") or "").strip()[:80]
            if name:
                if patch["tunnel"].get("enabled") is True:
                    ui["tunnels"][name] = {"enabled": True}
                else:
                    ui["tunnels"].pop(name, None)
        if "identity" in patch:
            # Window name/color override, keyed by directory so it sticks across
            # relaunches and covers every session under that dir.
            cwd = (patch.get("cwd") or "").rstrip("/")
            if cwd:
                ent = ui["identity"].get(cwd, {})
                if "name" in patch:
                    name = (patch.get("name") or "").strip()[:60]
                    if name:
                        ent["name"] = name
                    else:
                        ent.pop("name", None)
                if "color" in patch:
                    color = (patch.get("color") or "").strip()
                    if _is_hex_color(color):
                        ent["color"] = color
                    elif color == "":
                        ent.pop("color", None)
                if ent:
                    ui["identity"][cwd] = ent
                else:
                    ui["identity"].pop(cwd, None)
        try:
            with open(COCKPIT_UI_PATH, "w") as f:
                json.dump(ui, f, indent=2)
        except IOError:
            pass
        return ui


def cockpit_hosts():
    try:
        with open(HOSTS_PATH) as f:
            return [h for h in json.load(f).get("hosts", []) if h.get("ssh")]
    except (IOError, json.JSONDecodeError):
        return []


def _set_tunnel(name, up, error=""):
    with _tstate_lock:
        prev = _tunnel_state.get(name, {})
        if prev.get("up") != up:
            prev["since"] = time.time()
        prev.update({"up": up, "error": error})
        prev.setdefault("since", time.time())
        _tunnel_state[name] = prev


# Per-host tunnel control: a "run" Event the worker parks on when the host is
# paused, plus the live ssh child so a pause can terminate it immediately.
_tunnel_ctl = {}  # name -> {"run": threading.Event, "proc": Popen | None}


def _tunnel_paused(name):
    ctl = _tunnel_ctl.get(name)
    return bool(ctl) and not ctl["run"].is_set()


def _tunnel_loop(host):
    """Keep one SSH local-forward alive while the host is enabled. Paused →
    terminate the child and park on the run event. Down-but-enabled → retry
    with exponential backoff (3s → 60s, reset on success) so an unreachable
    host (off VPN, machine gone) isn't hammered forever."""
    name = host.get("name", host["ssh"])
    ctl = _tunnel_ctl[name]
    lport = int(host["local_port"])
    cmd = [
        "ssh", "-N", "-T",
        "-o", "BatchMode=yes",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ConnectTimeout=10",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        "-o", "StrictHostKeyChecking=accept-new",
        # Never multiplex: with a user ControlMaster auto+ControlPersist config
        # our tunnel would daemonize as (or ride) a mux master — the child we
        # watch exits, liveness tracking lies, and the forward outlives us as
        # an unkillable PPID-1 orphan. Own connection, own forward, always.
        "-o", "ControlMaster=no",
        "-o", "ControlPath=none",
        "-L", f"127.0.0.1:{lport}:127.0.0.1:{LOCAL_COLLECTOR}",
        host["ssh"],
    ]
    backoff = 3
    while True:
        if _shutting_down:
            return
        if not ctl["run"].is_set():
            _set_tunnel(name, False, "")
            ctl["run"].wait()
            backoff = 3
            continue
        proc = None
        started = time.time()
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE)
            ctl["proc"] = proc
            time.sleep(2)
            if proc.poll() is None:
                _set_tunnel(name, True)
            # Watch the child; a pause mid-flight terminates it promptly.
            while proc.poll() is None:
                if not ctl["run"].is_set():
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    break
                time.sleep(0.5)
            err = (proc.stderr.read() or b"").decode(errors="replace")[-200:] \
                if proc.stderr else ""
            proc.wait()
            _set_tunnel(name, False, "" if not ctl["run"].is_set()
                        else (err.strip() or "tunnel exited"))
            # Self-heal a stale forward: an orphaned ssh (e.g. from a previous
            # dashboard that died without cleanup) squatting on our local port
            # makes every retry fail with "bind: Address already in use" — kill
            # the exact stale holder before the next attempt. Our own child has
            # already exited by this point, so the pattern can't match it.
            if "Address already in use" in err or "bind:" in err:
                subprocess.run(
                    ["pkill", "-f", f"ssh -N -T.*127.0.0.1:{lport}:"],
                    capture_output=True, timeout=5)
        except Exception as e:
            _set_tunnel(name, False, str(e))
        finally:
            ctl["proc"] = None
        # Only an attempt that clearly outlived connect+bind counts as "was
        # established" and resets the backoff; quick failures (connect timeout,
        # bind refusal) keep doubling so flaky hosts aren't hammered.
        if time.time() - started > 20:
            backoff = 3
        if ctl["run"].is_set() and not _shutting_down:
            # Backoff, but wake early if the host gets paused meanwhile.
            slept = 0.0
            while slept < backoff and ctl["run"].is_set():
                time.sleep(0.5)
                slept += 0.5
            backoff = min(backoff * 2, 60)


def set_tunnel_enabled(name, enabled):
    """Flip a host's tunnel on/off: persist the choice, then wake or park the
    worker (terminating the live ssh child on pause)."""
    update_cockpit_ui({"tunnel": {"name": name, "enabled": bool(enabled)}})
    ctl = _tunnel_ctl.get(name)
    if not ctl:
        return {"ok": False, "error": "unknown host"}
    if enabled:
        ctl["run"].set()
    else:
        ctl["run"].clear()
        proc = ctl.get("proc")
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
    return {"ok": True, "name": name, "enabled": bool(enabled)}


_shutting_down = False


def _kill_tunnel_children(*_args):
    """Shut tunnels down for good: park every worker FIRST (so none can spawn
    a fresh ssh between our cleanup and process death — that's how orphans
    were born), then terminate the live children."""
    global _shutting_down
    _shutting_down = True
    for ctl in _tunnel_ctl.values():
        ctl["run"].clear()
    try:
        stop_port_forwards()
    except Exception:
        pass
    for ctl in _tunnel_ctl.values():
        proc = ctl.get("proc")
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass


def _sigterm(_sig, _frame):
    _kill_tunnel_children()
    sys.exit(0)   # runs atexit handlers too (terminate twice is harmless)


def start_cockpit_tunnels():
    ui = load_cockpit_ui()
    for host in cockpit_hosts():
        if not host.get("local_port"):
            continue
        name = host.get("name", host["ssh"])
        ev = threading.Event()
        if tunnel_enabled(ui, name):
            ev.set()
        _tunnel_ctl[name] = {"run": ev, "proc": None}
        threading.Thread(target=_tunnel_loop, args=(host,), daemon=True).start()
    atexit.register(_kill_tunnel_children)
    signal.signal(signal.SIGTERM, _sigterm)


def fetch_collector(port, timeout=1.0):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/status",
                                    timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception:
        return None


def _launcher_dirs():
    """[(normalized_dir, name, color)] longest-first, from the launcher config —
    the single source of truth for a session's window identity/color."""
    out = []
    for p in load_config():
        d = p.get("directory")
        if not d:
            continue
        out.append((os.path.expanduser(d).rstrip("/"), p.get("name", ""),
                    p.get("background", "")))
    out.sort(key=lambda t: len(t[0]), reverse=True)
    return out


def _identity_overrides(ui):
    """[(dir, name, color)] longest-first, from user identity overrides."""
    items = []
    for cwd, v in (ui.get("identity") or {}).items():
        items.append((cwd.rstrip("/"), v.get("name", ""), v.get("color", "")))
    items.sort(key=lambda t: len(t[0]), reverse=True)
    return items


def apply_identity(sess, overrides):
    """User overrides win over anything derived — name and/or color."""
    cwd = (sess.get("cwd") or "").rstrip("/")
    for norm, name, color in overrides:
        if norm and (cwd == norm or cwd.startswith(norm + "/")):
            if name:
                sess["window_name"] = name
            if color:
                sess["window_color"] = color
            break
    return sess


def enrich(sess, overrides):
    """Give a session its window name/color by matching cwd to the launcher
    config, unless it already carried explicit identity from its shell; then
    apply any user override on top."""
    cwd = (sess.get("cwd") or "").rstrip("/")
    for norm, name, color in _launcher_dirs():
        if norm and (cwd == norm or cwd.startswith(norm + "/")):
            # The launcher-config name is what launched windows are stamped
            # with (--title=<name>) — keep it separately for click-to-focus,
            # because the display name may be a user identity override.
            if name:
                sess["launch_title"] = name
            if not sess.get("window_name"):
                sess["window_name"] = name
            if not sess.get("window_color"):
                sess["window_color"] = color
            break
    return apply_identity(sess, overrides)


def cockpit_live():
    """Merge local + every configured remote collector into one machine list."""
    ui = load_cockpit_ui()
    overrides = _identity_overrides(ui)
    labels = ui.get("labels", {})
    machines = []
    local = fetch_collector(LOCAL_COLLECTOR)
    machines.append({
        "name": local.get("machine", "mac") if local else "mac",
        "label": "this mac",
        "reachable": local is not None,
        "error": "" if local else "local collector down",
        "local": True,
        "paused": False,
        "sessions": [enrich(s, overrides) for s in local.get("sessions", [])] if local else [],
    })
    wtitles = host_window_titles()
    for host in cockpit_hosts():
        name = host.get("name", host["ssh"])
        paused = _tunnel_paused(name)
        if paused:
            # Deliberately offline — not an error, no session cards, but the
            # section stays listed so the user can toggle it back on.
            machines.append({
                "name": name, "label": host["ssh"], "host": name,
                "reachable": False, "error": "", "local": False,
                "paused": True, "sessions": [],
            })
            continue
        with _tstate_lock:
            ts = dict(_tunnel_state.get(name, {}))
        data = fetch_collector(host["local_port"]) if ts.get("up") else None
        # Remote sessions get user overrides but not the Mac launcher config —
        # except launch_title, joined by ssh target: the launcher SSH project
        # pointing at this box names the locked local window they live in.
        sessions = [apply_identity(s, overrides) for s in data.get("sessions", [])] if data else []
        wtitle = wtitles.get(name, "")
        for s in sessions:
            if wtitle and not s.get("launch_title"):
                s["launch_title"] = wtitle
        machines.append({
            "name": data.get("machine", name) if data else name,
            "label": host["ssh"],
            "host": name,
            "reachable": data is not None,
            "error": "" if data else (ts.get("error") or "tunnel down"),
            "local": False,
            "paused": False,
            "sessions": sessions,
        })

    # Overlay user-set custom note labels; hand the manual order to the client.
    for m in machines:
        for s in m.get("sessions", []):
            s["custom_title"] = labels.get(s.get("session_id", ""), "")
    return {"machines": machines, "order": ui.get("order", [])}


# ---- Account usage strip -----------------------------------------------------
# Mirrors Claude Code's /usage screen: reads the user's own OAuth access token
# from the macOS Keychain (never persisted/logged) and queries Anthropic's
# usage endpoint. Cached & throttled so the 60s UI poll never triggers more
# than one upstream call per USAGE_TTL, and a stale-but-valid payload is served
# if a refresh fails. The cockpit degrades silently (available:false) on any
# error — no token, expired token, network failure, or shape change.
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
USAGE_TTL = 120  # seconds between upstream refreshes
_usage_lock = threading.Lock()
_usage_cache = {"data": {"available": False}, "at": 0.0}


def _keychain_oauth_token():
    """Read the Claude Code OAuth access token from the Keychain.

    Returns (token, None) on success or (None, reason). Never logs the token.
    Falls back to ~/.claude/.credentials.json (Linux format) if present.
    """
    raw = ""
    try:
        raw = subprocess.run(
            ["security", "find-generic-password", "-s",
             "Claude Code-credentials", "-w"],
            capture_output=True, text=True, timeout=4).stdout.strip()
    except Exception:
        raw = ""
    if not raw:
        try:
            with open(os.path.expanduser("~/.claude/.credentials.json")) as f:
                raw = f.read().strip()
        except Exception:
            return None, "no-credentials"
    try:
        oauth = json.loads(raw).get("claudeAiOauth", {})
    except Exception:
        return None, "bad-credentials"
    tok = oauth.get("accessToken")
    if not tok:
        return None, "no-token"
    exp = oauth.get("expiresAt")
    if isinstance(exp, (int, float)) and exp <= time.time() * 1000:
        return None, "expired"
    return tok, None


def _fetch_usage_upstream():
    """Call the usage endpoint and normalize it. Raises on any failure."""
    tok, reason = _keychain_oauth_token()
    if not tok:
        raise RuntimeError(reason or "no-token")
    req = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {tok}",
        "anthropic-beta": "oauth-2025-04-20",
        "Content-Type": "application/json",
        "User-Agent": "agent-cockpit/1.0",
    })
    with urllib.request.urlopen(req, timeout=4) as r:
        payload = json.loads(r.read().decode())
    return _normalize_usage(payload)


def _pick(d, *keys):
    for k in keys:
        v = d.get(k)
        if v is not None:
            return v
    return None


def _normalize_usage(payload):
    """Map the upstream usage JSON to the cockpit's slim shape.

    Prefers the structured `limits[]` array (kind/group/percent/resets_at/
    scope.model), falling back to the flat five_hour / seven_day blocks.
    """
    session = None
    weekly = None
    models = []
    seen = set()
    for lim in (payload.get("limits") or []):
        if not isinstance(lim, dict):
            continue
        pct = lim.get("percent")
        if pct is None:
            continue
        entry = {"pct": round(float(pct)),
                 "resets_at": lim.get("resets_at")}
        group = lim.get("group")
        kind = lim.get("kind")
        scope = lim.get("scope") or {}
        model = (scope.get("model") or {}).get("display_name") if isinstance(scope, dict) else None
        if model:
            name = str(model)
            if name.lower() not in seen:
                seen.add(name.lower())
                models.append({"name": name, "pct": entry["pct"],
                               "resets_at": entry["resets_at"]})
        elif group == "session" or kind == "session":
            if session is None:
                session = entry
        elif kind == "weekly_all" or group == "weekly":
            if weekly is None:
                weekly = entry
    # Fallbacks from the flat blocks if limits[] was absent/incomplete.
    fh = payload.get("five_hour") or {}
    if session is None and fh.get("utilization") is not None:
        session = {"pct": round(float(fh["utilization"])),
                   "resets_at": fh.get("resets_at")}
    sd = payload.get("seven_day") or {}
    if weekly is None and sd.get("utilization") is not None:
        weekly = {"pct": round(float(sd["utilization"])),
                  "resets_at": sd.get("resets_at")}
    if session is None and weekly is None and not models:
        raise RuntimeError("empty-usage")
    return {
        "available": True,
        "session": session,
        "weekly": weekly,
        "models": models,
    }


def account_usage():
    """Return cached usage, refreshing at most once per USAGE_TTL.

    Serves the last good payload on refresh failure; returns
    {available:false} only if there has never been a successful fetch.
    """
    now = time.time()
    with _usage_lock:
        fresh = (now - _usage_cache["at"]) < USAGE_TTL
        if fresh:
            return _usage_cache["data"]
    # Refresh outside the lock so a slow upstream call can't block readers.
    try:
        data = _fetch_usage_upstream()
    except Exception:
        data = None
    with _usage_lock:
        if data is not None:
            _usage_cache["data"] = data
            _usage_cache["at"] = time.time()
        elif _usage_cache["data"].get("available"):
            # Keep serving the stale-but-valid payload; back off retries a bit
            # so a persistent failure doesn't hammer the endpoint every poll.
            _usage_cache["at"] = time.time() - (USAGE_TTL - 30)
        else:
            _usage_cache["data"] = {"available": False}
            _usage_cache["at"] = time.time()
        return _usage_cache["data"]


def load_status():
    """Pull the project-status repo (best effort) and return the card array."""
    try:
        subprocess.run(["git", "-C", STATUS_REPO, "pull", "--quiet", "--ff-only"],
                       capture_output=True, timeout=10)
    except Exception:
        pass  # offline / no repo — fall back to whatever is on disk
    try:
        with open(STATUS_JSON) as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError, FileNotFoundError):
        return []


def load_history(project, limit=30):
    """Return past versions of a project's card from git history (newest first)."""
    safe = os.path.basename(project)  # guard against path traversal
    if not safe:
        return []
    rel = f"status/{safe}.json"
    log = subprocess.run(
        ["git", "-C", STATUS_REPO, "log", "--format=%H", "--", rel],
        capture_output=True, text=True).stdout.strip()
    versions = []
    for sha in log.splitlines()[:limit]:
        show = subprocess.run(["git", "-C", STATUS_REPO, "show", f"{sha}:{rel}"],
                              capture_output=True, text=True)
        if show.returncode != 0:
            continue
        try:
            versions.append(json.loads(show.stdout))
        except json.JSONDecodeError:
            continue
    return versions

DEFAULT_PROJECTS = [
    {
        "name": "CXRO Website",
        "directory": "/Users/rhmiyakawa/Documents/Sites/cxro.lbl.gov/cxro-www-2026",
        "background": "#0d4d4d",
        "foreground": "#ffffff",
        "icon": "🌐"
    }
]


def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r") as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            pass
    return DEFAULT_PROJECTS.copy()


def save_config(projects):
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    with open(CONFIG_PATH, "w") as f:
        json.dump(projects, f, indent=2)


MOSH_SERVER_DEFAULT = "/opt/homebrew/bin/mosh-server"


def _tmux_session_name(title, directory):
    """tmux forbids '.' and ':' in session names; keep it to [A-Za-z0-9_-]."""
    base = title or os.path.basename(os.path.normpath(directory or "")) or "main"
    return re.sub(r"[^A-Za-z0-9_-]+", "-", base).strip("-") or "main"


def _remote_path(directory):
    """Shell-quote a remote path but leave a leading ~ / ~/ expandable."""
    if directory == "~":
        return "~"
    if directory.startswith("~/"):
        return "~/" + shlex.quote(directory[2:])
    return shlex.quote(directory)


def _remote_argv(ssh, directory, title, command, tmux, transport, mosh_server,
                 session=None, oneshot=False):
    """argv (after Ghostty's -e) for an ssh/mosh project.

    tmux=True attaches to (or creates) a persistent session named after the
    project, so closing the laptop or the window only detaches: the remote
    session (and the claude inside it) keeps running. transport="mosh" swaps
    ssh for mosh so the window itself also survives sleep / network changes.
    """
    cd = f"cd {_remote_path(directory)} && " if directory else ""
    if oneshot and command:
        # No tmux: run `command` once in this window, then stay in a login
        # shell (e.g. a sudo command the user types a password into).
        remote = f'{cd}{command}; exec "$SHELL" -l'
    elif tmux:
        name = _tmux_session_name(session, None) if session else _tmux_session_name(title, directory)
        remote = f"{cd}exec tmux new-session -A -s {name}"
        if command:
            # Only runs when the session is first created; -A ignores it on attach.
            remote += " " + shlex.quote(f'{command}; exec "$SHELL" -l')
    elif directory:
        remote = f"{cd}exec $SHELL -l"
    else:
        remote = None

    if transport == "mosh":
        argv = ["mosh", f"--server={mosh_server or MOSH_SERVER_DEFAULT}", ssh]
        if remote:
            # mosh-server execs its command without a shell, and non-login
            # sessions lack Homebrew's PATH: run it through a login zsh.
            argv += ["--", "/bin/zsh", "-lc", remote]
        return argv
    if remote:
        return ["ssh", "-t", ssh, remote]
    return ["ssh", ssh]


def launch_ghostty(directory, background, foreground="#ffffff", ssh=None, title=None, command=None,
                   tmux=False, transport="ssh", mosh_server=None, session=None,
                   oneshot=False):
    # Only expand ~ locally. For ssh entries `directory` is a remote path, so
    # leave ~ intact and let the remote shell expand it against its own $HOME.
    if not ssh:
        directory = os.path.expanduser(directory)
    # Launch via LaunchServices (`open -n`) instead of exec'ing the bundle's
    # inner binary: a directly-exec'd ghostty inherits its TCC "responsible
    # process" from this launchd-run dashboard, so macOS silently denies it
    # Documents/Desktop access (EPERM, no permission prompt). An instance
    # launched by `open` is its own responsible process and gets Ghostty.app's
    # normal TCC grants and prompts.
    cmd = [
        "open", "-na", "/Applications/Ghostty.app", "--args",
        f"--background={background}",
        f"--foreground={foreground}",
    ]
    if title:
        # `title` is a Ghostty config key: it both sets the window title AND locks
        # it against shell/OSC overrides, so the Cockpit can focus the window by
        # this deterministic name (project name) later via Hammerspoon.
        cmd.append(f"--title={title}")
    if ssh:
        # SSH into remote server. Pass argv as separate tokens (Ghostty's -e
        # wants command + each arg distinct; a single glued "ssh host" string
        # is exec'd as a program literally named that, and silently fails).
        # For ssh entries `directory` is the *remote* working dir; see
        # _remote_argv for the plain / tmux / mosh variants.
        cmd.append("-e")
        cmd.extend(_remote_argv(ssh, directory, title, command, tmux, transport, mosh_server,
                                session, oneshot))
    else:
        # Local directory
        cmd.append(f"--working-directory={directory}")
        if command:
            # Optional startup command (config key "command"): run it in the
            # project directory, then hand off to a login shell so the window
            # stays interactive after the command exits (e.g. Ctrl-C on a dev
            # server drops to a normal shell instead of closing the window).
            shell = os.environ.get("SHELL", "/bin/zsh")
            cmd.extend(["-e", shell, "-lc", f'{command}; exec "$SHELL" -l'])
    try:
        # Scrub Claude-session env vars before launching. If the dashboard was
        # (re)started from inside a Claude session, its environment carries
        # CLAUDECODE / CLAUDE_CODE_CHILD_SESSION / CLAUDE_CODE_SESSION_ID etc.;
        # a `claude` started in the new window would inherit them, think it's a
        # child session of that Claude, and silently turn OFF transcript
        # persistence (breaking /fork and --resume for that session).
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE")}
        subprocess.Popen(cmd, start_new_session=True, env=env)
        return True
    except Exception as e:
        print(f"Error launching ghostty: {e}")
        return False


# ---- Laptop / Mac mini homes -------------------------------------------------
# Each launcher project lives on the laptop ("local") or the Mac mini ("mini"),
# its `home`. A plain card click launches it at home; projects allowed on both
# (`hosts`, default both) also get an "open on the other machine" button. Mini
# launches are always mosh + a persistent tmux session (`tmux_session`, or one
# derived from the name). Entries whose `ssh` names some OTHER host are generic
# remotes and keep the old explicit ssh/tmux/mosh behaviour untouched.
MINI_SSH = "rm-mini"
HOSTS = ("local", "mini")
AREAS = ("hooktheory", "euvt", "cxro", "personal", "system")
HOME_DIR = os.path.expanduser("~")
CLAUDE_GITIGNORE = os.path.expanduser("~/.claude/.gitignore")
CLAUDE_SYNC = os.path.expanduser("~/.claude/sync.sh")
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]


def _is_generic_remote(p):
    ssh = (p.get("ssh") or "").strip()
    return bool(ssh) and ssh != MINI_SSH


def project_home(p):
    if _is_generic_remote(p):
        return "remote"
    if p.get("home") in HOSTS:
        return p["home"]
    return "mini" if (p.get("ssh") or "").strip() == MINI_SSH else "local"


def project_hosts(p):
    if _is_generic_remote(p):
        return []
    hosts = [h for h in (p.get("hosts") or []) if h in HOSTS]
    return hosts or list(HOSTS)


def project_tmux_session(p):
    explicit = (p.get("tmux_session") or "").strip()
    if explicit:
        return _tmux_session_name(explicit, None)
    return _tmux_session_name(p.get("name"), p.get("directory"))


def project_path(p):
    """Absolute path of the project. The mini uses the same home path."""
    return os.path.normpath(os.path.expanduser(p.get("directory") or "~"))


def _mini_dir(directory):
    """Directory as the mini should see it: ~/… form when under our home."""
    d = os.path.normpath(os.path.expanduser(directory or "~"))
    if d == HOME_DIR:
        return "~"
    if d.startswith(HOME_DIR + "/"):
        return "~/" + d[len(HOME_DIR) + 1:]
    return d


def find_project(name):
    for p in load_config():
        if isinstance(p, dict) and p.get("name") == name:
            return p
    return None


def window_title(p, host=None):
    """The locked Ghostty --title for project `p`'s window on `host`. The home
    host's window is titled with the bare project name (other code — Cockpit
    joins, host_window_titles — relies on that); the other host's window gets
    "<name> · Local" / "<name> · Minerva"."""
    name = p.get("name") or ""
    if not name or _is_generic_remote(p):
        return name
    host = host or project_home(p)
    if host == project_home(p) or host not in HOST_LABEL:
        return name
    return f"{name} \u00b7 {HOST_LABEL[host]}"


def window_title_candidates(p, host=None):
    """Titles an existing window of `p` on `host` may carry, best first: the
    current scheme, then the legacy "<name> @mini" stamp of older mini windows."""
    host = host or project_home(p)
    out = [window_title(p, host)]
    if host == "mini" and not _is_generic_remote(p) and p.get("name"):
        out.append(f"{p['name']} @mini")
    if host == "local" and out[0] != p.get("name"):
        out.append(f"{p['name']} \u00b7 Laptop")   # before "Laptop" became "Local"
    return [t for i, t in enumerate(out) if t and t not in out[:i]]


def resolve_launch(p, host=None):
    """kwargs for launch_ghostty() for project `p` on `host` (default: home)."""
    base = {
        "directory": p.get("directory") or "~",
        "background": p.get("background") or "#1a1a2e",
        "foreground": p.get("foreground") or "#ffffff",
        # The window --title is the project name on its home host (the
        # Cockpit and the Launcher find windows by it); a window on the
        # NON-home host gets "<name> · <Host>" so each host's window is
        # found independently. See window_title().
        "title": window_title(p, host) or None,
        "command": p.get("command") or None,
    }
    if _is_generic_remote(p):
        return dict(base, ssh=p["ssh"].strip(), tmux=bool(p.get("tmux")),
                    transport=p.get("transport") or "ssh",
                    mosh_server=p.get("mosh_server"),
                    session=(p.get("tmux_session") or None))
    host = host or project_home(p)
    if host not in project_hosts(p):
        raise ValueError(f"{p.get('name')} can't launch on {host}")
    if host == "mini":
        return dict(base, directory=_mini_dir(base["directory"]), ssh=MINI_SSH,
                    tmux=p.get("tmux", True) is not False,
                    transport="ssh" if p.get("transport") == "ssh" else "mosh",
                    mosh_server=p.get("mosh_server") or MOSH_SERVER_DEFAULT,
                    session=project_tmux_session(p))
    return dict(base, ssh=None, tmux=False, transport="ssh", mosh_server=None,
                session=None)


def claude_memory_key(path):
    """~/.claude/projects/<key> folder name: every non-alphanumeric -> '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


# ---- Mini tmux poller ----------------------------------------------------------
# A background thread asks the mini for its tmux sessions every ~15 s (and,
# every ~60 s, whether the non-home copy of each two-host project has
# uncommitted changes). Requests only ever read the cache, never block on ssh.
MINI_POLL_SECS = 15
DIRTY_POLL_SECS = 60
_mini_cache = {"reachable": None, "updated": 0, "sessions": {}, "dirty": {}, "vpns": None,
               "present": None}
_mini_lock = threading.Lock()
_mini_wake = threading.Event()
_CLAUDE_CMD = re.compile(r"^(claude|\d+\.\d+\.\d+)$")

# ---- VPNs on the mini -----------------------------------------------------------
# Both VPNs run on the mini. The same poll ssh call reports, per VPN, whether
# its openvpn process exists and which interface routes to a host behind it;
# for euvtech it also greps the VPN tmux pane for the SAML sign-in URL and
# "Initialization Sequence Completed" lines. ([o]penvpn keeps pgrep -f from
# matching this very script's command line.)
VPN_EUVTECH_SESSION = "VPN-euvtech-mini"
VPN_EUVTECH_PROJECT = "VPN euvtech"
VPN_FAST_POLL_SECS = 4
VPN_ACTION_FAST_SECS = 120        # poll fast this long after Connect/Restart
_vpn_fast_until = 0.0
_SHELLS = {"zsh", "-zsh", "bash", "-bash", "sh", "-sh", "fish", "-fish"}
_VPN_SNIPPET = r"""
_vif() { route -n get "$1" 2>/dev/null | awk '/interface:/{print $2; exit}'; }
printf 'V\tcxro_proc\t%s\n' "$(pgrep -f '[o]penvpn --config .*rose\.ovpn' >/dev/null && echo 1 || echo 0)"
printf 'V\tcxro_if\t%s\n' "$(_vif 192.168.1.50)"
if pgrep -f '[o]penvpn --config .*euvtech' >/dev/null; then
  printf 'V\teuv_proc\t1\n'
  printf 'V\teuv_if\t%s\n' "$(_vif aires-compute-gateway.euvtech.com)"
  tmux capture-pane -p -J -t {sess} -S -3000 2>/dev/null \
    | grep -E 'WEB_AUTH|https://|Initialization Sequence Completed' | tail -n 60 | sed 's/^/VL\t/'
else
  printf 'V\teuv_proc\t0\n'
fi
""".replace("{sess}", VPN_EUVTECH_SESSION)
# The SAML URL ends at whitespace, quotes, parens or angle brackets: openvpn
# logs it wrapped in '...', and a trailing quote corrupts the RelayState.
_SIGNIN_URL = re.compile(r"https://[^\s'\"()<>]+")


def euvtech_state(proc, iface, pane_text):
    """{state, signin_url?} for euvtech from the poll facts. Pure; unit-tested.

    down: no openvpn. auth_pending: the newest sign-in URL comes after the
    newest "Initialization Sequence Completed" (or nothing completed yet).
    up: routed via a utun. starting: anything else.
    """
    if not proc:
        return {"state": "down"}
    url, url_i, done_i = None, -1, -1
    for i, line in enumerate((pane_text or "").splitlines()):
        if "Initialization Sequence Completed" in line:
            done_i = i
        if "WEB_AUTH" in line or "/saml/" in line:
            found = _SIGNIN_URL.findall(line)
            if found:
                url, url_i = found[-1], i
    if url and url_i > done_i:
        return {"state": "auth_pending", "signin_url": url}
    if (iface or "").startswith("utun"):
        return {"state": "up"}
    if done_i < 0:
        return dict({"state": "auth_pending"}, **({"signin_url": url} if url else {}))
    return {"state": "starting"}


def _parse_vpn_lines(lines):
    facts, pane = {}, []
    for line in lines:
        parts = line.split("\t", 2)
        if parts[0] == "V" and len(parts) >= 2:
            facts[parts[1]] = parts[2].strip() if len(parts) > 2 else ""
        elif parts[0] == "VL":
            pane.append(parts[1] if len(parts) > 1 else "")
    cxro_up = facts.get("cxro_proc") == "1" and facts.get("cxro_if", "").startswith("utun")
    return {"cxro": {"state": "up" if cxro_up else "down"},
            "euvtech": euvtech_state(facts.get("euv_proc") == "1",
                                     facts.get("euv_if", ""), "\n".join(pane))}


def _run(argv, timeout=30, cwd=None):
    """(returncode, combined output); rc 124 on timeout, 127 if not found."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           cwd=cwd, stdin=subprocess.DEVNULL)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired as e:
        out = e.stdout or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        return 124, out
    except OSError as e:
        return 127, str(e)


def _run_on(host, script, timeout=30):
    """Run a shell snippet in a login zsh on `host` ("local" or "mini")."""
    if host == "mini":
        return _run(["ssh", *SSH_OPTS, MINI_SSH, "zsh -lc " + shlex.quote(script)],
                    timeout=timeout)
    return _run(["/bin/zsh", "-lc", script], timeout=timeout)


def _dirty_targets():
    """[(project name, other host, abs path)] for two-host projects."""
    out = []
    for p in load_config():
        if not isinstance(p, dict) or _is_generic_remote(p):
            continue
        hosts = project_hosts(p)
        home = project_home(p)
        if len(hosts) < 2 or not p.get("directory"):
            continue
        path = project_path(p)
        if path == HOME_DIR:
            continue
        other = "local" if home == "mini" else "mini"
        out.append((p.get("name", ""), other, path))
    return out


_DIRTY_SNIPPET = ('if [ -d {q} ] && git -C {q} rev-parse --is-inside-work-tree '
                  '>/dev/null 2>&1; then printf "DIRTY\\t%s\\t%s\\n" {n} '
                  '"$(git -C {q} status --porcelain 2>/dev/null | wc -l | tr -d \' \')"; fi')


def _presence_targets():
    """[(project name, abs path)] whose copy may exist on either machine (the
    launcher shows a card in each column where the directory exists)."""
    out = []
    for p in load_config():
        if not isinstance(p, dict) or _is_generic_remote(p) or not p.get("name"):
            continue
        out.append((p["name"], project_path(p)))
    return out


def _poll_mini_once(check_dirty):
    script = ('tmux list-sessions -F "S\t#{session_name}\t#{session_attached}" 2>/dev/null; '
              'tmux list-panes -a -F "P\t#{session_name}\t#{pane_current_command}" 2>/dev/null; ')
    targets = _dirty_targets() if check_dirty else []
    mini_t = [(n, path) for n, other, path in targets if other == "mini"]
    for i, (n, path) in enumerate(mini_t):
        script += _DIRTY_SNIPPET.format(q=shlex.quote(path), n=i) + "; "
    pres_t = _presence_targets()
    for i, (n, path) in enumerate(pres_t):
        script += f"[ -d {shlex.quote(path)} ] && echo HAS{i}; "
    script += _VPN_SNIPPET + "\necho OK"
    rc, out = _run_on("mini", script, timeout=25)
    reachable = rc == 0 and "OK" in out.splitlines()
    sessions, dirty = {}, {}
    present = set()
    vpns = _parse_vpn_lines(out.splitlines()) if reachable else None
    if reachable:
        for line in out.splitlines():
            parts = line.split("\t")
            if parts[0] == "S" and len(parts) >= 3:
                try:
                    att = int(parts[2])
                except ValueError:
                    att = 0
                sessions[parts[1]] = {"attached": att, "claude": False, "panes": 0}
            elif parts[0] == "P" and len(parts) >= 3:
                s = sessions.setdefault(parts[1], {"attached": 0, "claude": False, "panes": 0})
                s["panes"] += 1
                if _CLAUDE_CMD.match(parts[2].strip()):
                    s["claude"] = True
            elif parts[0].startswith("HAS") and parts[0][3:].isdigit():
                k = int(parts[0][3:])
                if k < len(pres_t):
                    present.add(pres_t[k][0])
            elif parts[0] == "DIRTY" and len(parts) >= 3:
                try:
                    n = int(parts[2])
                    name = mini_t[int(parts[1])][0]
                except (ValueError, IndexError):
                    continue
                if n:
                    dirty[name] = {"host": "mini", "files": n}
    if check_dirty:
        for name, other, path in targets:
            if other != "local" or not os.path.isdir(path):
                continue
            rc2, o2 = _run(["git", "-C", path, "status", "--porcelain"], timeout=15)
            if rc2 == 0 and o2.strip():
                dirty[name] = {"host": "local", "files": len(o2.strip().splitlines())}
    with _mini_lock:
        _mini_cache["reachable"] = reachable
        _mini_cache["updated"] = time.time()
        _mini_cache["sessions"] = sessions if reachable else {}
        _mini_cache["vpns"] = vpns
        if reachable:
            _mini_cache["present"] = sorted(present)
        if check_dirty:
            # Keep the laptop-side results even if the mini is unreachable.
            if not reachable:
                dirty.update({k: v for k, v in _mini_cache["dirty"].items()
                              if v.get("host") == "mini"})
            _mini_cache["dirty"] = dirty


def _mini_poll_loop():
    last_dirty = 0
    while True:
        try:
            now = time.time()
            check = now - last_dirty >= DIRTY_POLL_SECS
            _poll_mini_once(check)
            if check:
                last_dirty = now
            reconcile_port_forwards()
        except Exception as e:  # never let the poller die
            print(f"mini poll error: {e}")
        _mini_wake.wait(VPN_FAST_POLL_SECS if _vpn_fast() else MINI_POLL_SECS)
        _mini_wake.clear()


def _vpn_fast():
    """Poll every ~4 s while euvtech waits for sign-in or right after an action."""
    with _mini_lock:
        v = _mini_cache.get("vpns") or {}
    return (v.get("euvtech", {}).get("state") == "auth_pending"
            or time.time() < _vpn_fast_until)


def start_mini_poller():
    threading.Thread(target=_mini_poll_loop, name="mini-poll", daemon=True).start()


def mini_sessions():
    """Cached mini tmux state, mapped onto launcher projects."""
    with _mini_lock:
        c = json.loads(json.dumps(_mini_cache))
    out = {"reachable": bool(c["reachable"]), "pending": c["reachable"] is None,
           "updated": c["updated"], "sessions": c["sessions"], "dirty": c["dirty"],
           "vpns": c.get("vpns") or {"cxro": {"state": "unknown"},
                                     "euvtech": {"state": "unknown"}},
           "fast": _vpn_fast(), "projects": {},
           # Which projects have a directory on each machine (None = not yet known).
           "present_mini": c.get("present"),
           "present_local": [n for n, path in _presence_targets() if os.path.isdir(path)]}
    for p in load_config():
        if not isinstance(p, dict) or "mini" not in project_hosts(p) or _is_generic_remote(p):
            continue
        sess = project_tmux_session(p)
        s = c["sessions"].get(sess)
        out["projects"][p.get("name", "")] = {
            "session": sess, "live": bool(s),
            "attached": (s or {}).get("attached", 0),
            "claude": bool((s or {}).get("claude")),
        }
    out["forwards"] = port_forward_status()
    return out


# ---- Port forwards for Minerva projects ------------------------------------------
# A project's `forward_ports` (e.g. [5173, ..., 5178]) are forwarded from the mini
# to this laptop's localhost while its tmux session runs on the mini (or for a
# short grace period after a launch, before the poller has seen the session).
# mosh can't forward ports, so each project gets its own `ssh -N -L ...`, which
# reconcile_port_forwards() starts, restarts and stops after every mini poll.
# A port already in use here (e.g. the Local copy's dev server) is skipped and
# reported "busy"; the tunnel is restarted to pick it up once it frees.
PF_TAG = "ghostty-launcher-port-forward"   # in argv, to reap orphans at startup
PF_LAUNCH_GRACE_SECS = 90
PF_MAX_PORTS = 32
_pf = {}            # project name -> {"proc", "ports", "busy", "started", "error", "fails", "next_try", "log"}
_pf_grace = {}      # project name -> forward until (time)
_pf_lock = threading.Lock()


def parse_forward_ports(spec):
    """[5173, "5174-5176", "3000"] or "5173-5178, 3000" -> sorted unique ints."""
    if isinstance(spec, (int, str)):
        spec = [spec]
    ports = set()
    for item in spec or []:
        for part in str(item).replace(",", " ").split():
            a, _, b = part.partition("-")
            try:
                lo, hi = int(a), int(b or a)
            except ValueError:
                continue
            if 1 <= lo <= hi <= 65535 and hi - lo < PF_MAX_PORTS:
                ports.update(range(lo, hi + 1))
    return sorted(ports)[:PF_MAX_PORTS]


def _port_free(port):
    """Nothing listens on localhost:port here (IPv4 or IPv6 loopback)."""
    import socket
    for fam, addr in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(fam, socket.SOCK_STREAM) as s:
                # Like ssh/vite: lingering TIME_WAIT connections don't count,
                # only a live listener does.
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind((addr, port))
        except OSError as e:
            if fam == socket.AF_INET6 and e.errno in (47, 49):   # no IPv6 loopback
                continue
            return False
    return True


def _pf_alive(ent):
    return bool(ent and ent.get("proc") and ent["proc"].poll() is None)


def _pf_stop(name):
    ent = _pf.get(name)
    proc = ent and ent.get("proc")
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    if ent:
        ent["proc"] = None
        ent["ports"] = []


def _pf_start(name, ports, busy):
    ent = _pf.setdefault(name, {"fails": 0, "next_try": 0})
    log = tempfile.TemporaryFile()
    cmd = ["ssh", "-N", "-T", *SSH_OPTS,
           "-o", "ExitOnForwardFailure=yes",
           "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
           "-o", "ControlMaster=no", "-o", "ControlPath=none",
           "-o", "PermitLocalCommand=no", "-o", f"LocalCommand={PF_TAG}"]
    for port in ports:
        cmd += ["-L", f"{port}:localhost:{port}"]
    cmd.append(MINI_SSH)
    ent.update(proc=subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=log),
               ports=list(ports), busy=list(busy), started=time.time(),
               error="", log=log)


def _pf_note_exit(name):
    """A tunnel died on its own: keep its error and back off before retrying."""
    ent = _pf[name]
    err = ""
    log = ent.get("log")
    if log:
        try:
            log.seek(0)
            err = log.read().decode(errors="replace").strip().splitlines()
            err = err[-1][:200] if err else ""
            log.close()
        except Exception:
            pass
    lived = time.time() - ent.get("started", 0)
    ent["fails"] = 0 if lived > 60 else ent.get("fails", 0) + 1
    ent["next_try"] = time.time() + min(3 * 2 ** ent["fails"], 60)
    ent.update(proc=None, ports=[], log=None, error=err or "ssh exited")


def reconcile_port_forwards():
    """Start, restart or stop each project's tunnel to match what's wanted."""
    with _mini_lock:
        reachable = bool(_mini_cache.get("reachable"))
        sessions = dict(_mini_cache.get("sessions") or {})
    now = time.time()
    wanted = {}
    for p in load_config():
        if not isinstance(p, dict) or _is_generic_remote(p) or "mini" not in project_hosts(p):
            continue
        ports = parse_forward_ports(p.get("forward_ports"))
        name = p.get("name", "")
        if ports and (project_tmux_session(p) in sessions or _pf_grace.get(name, 0) > now):
            wanted[name] = ports
    with _pf_lock:
        for name in list(_pf):
            if name not in wanted:
                _pf_stop(name)
                _pf.pop(name, None)
        for name, ports in wanted.items():
            ent = _pf.get(name)
            if ent and ent.get("proc") and not _pf_alive(ent):
                _pf_note_exit(name)
            if _pf_alive(ent):
                cur = set(ent["ports"])
                # Restart when the port list changed or a busy port came free.
                freed = [x for x in ports if x not in cur and _port_free(x)]
                if cur - set(ports) or freed:
                    _pf_stop(name)
                else:
                    ent["busy"] = [x for x in ports if x not in cur]
                    continue
            ent = _pf.setdefault(name, {"fails": 0, "next_try": 0})
            free = [x for x in ports if _port_free(x)]
            ent["busy"] = [x for x in ports if x not in free]
            if free and reachable and now >= ent.get("next_try", 0):
                _pf_start(name, free, ent["busy"])


def port_forward_status():
    out = {}
    with _pf_lock:
        for name, ent in _pf.items():
            alive = _pf_alive(ent)
            out[name] = {
                "state": ("up" if time.time() - ent.get("started", 0) > 3 else "starting")
                         if alive else ("error" if ent.get("error")
                                        else "busy" if ent.get("busy") else "waiting"),
                "ports": ent.get("ports", []) if alive else [],
                "busy": ent.get("busy", []),
                "error": "" if alive else ent.get("error", ""),
            }
    return out


def port_forward_kick(p):
    """A project was just launched on the mini: forward its ports right away."""
    if not parse_forward_ports(p.get("forward_ports")):
        return
    _pf_grace[p.get("name", "")] = time.time() + PF_LAUNCH_GRACE_SECS
    threading.Thread(target=reconcile_port_forwards, daemon=True).start()


def stop_port_forwards():
    with _pf_lock:
        for name in list(_pf):
            _pf_stop(name)


# ---- VPN actions -----------------------------------------------------------------
# Connect / Disconnect only ever touch the euvtech VPN tmux session, and only
# when its pane is in the expected state; openvpn is never killed (Ctrl-C lets
# it clean up its routes). cxro restart needs root, so it opens a window on
# the mini where the user types the sudo password.
_EUV_PANE = r"""
s={sess}
if ! tmux has-session -t "=$s" 2>/dev/null; then echo NOSESSION; exit 0; fi
cmd=$(tmux display-message -p -t "=$s:" '#{{pane_current_command}}')
tty=$(tmux display-message -p -t "=$s:" '#{{pane_tty}}')
procs=$(ps -o command= -t "${{tty#/dev/}}" 2>/dev/null)
running=0; pgrep -f '[o]penvpn --config .*euvtech' >/dev/null && running=1
{action}
"""
_EUV_CONNECT = _EUV_PANE.format(sess=VPN_EUVTECH_SESSION, action=r"""
if [ $running = 1 ]; then echo RUNNING; exit 0; fi
if printf '%s\n' "$procs" | grep -qE 'euvtech-split|openvpn|^sudo'; then echo "BUSY $cmd"; exit 0; fi
case "$cmd" in
  zsh|-zsh|bash|-bash|sh|-sh|fish|-fish) tmux send-keys -t "=$s:" 'euvtech-split' Enter; echo SENT ;;
  *) echo "BUSY $cmd" ;;
esac
""")
_EUV_DISCONNECT = _EUV_PANE.format(sess=VPN_EUVTECH_SESSION, action=r"""
if printf '%s\n' "$procs" | grep -q 'openvpn'; then tmux send-keys -t "=$s:" C-c; echo SENT
elif [ $running = 1 ]; then echo ELSEWHERE
else echo NOTRUNNING; fi
""")


def _vpn_kick():
    """After an action: poll fast for a while, starting now."""
    global _vpn_fast_until
    _vpn_fast_until = time.time() + VPN_ACTION_FAST_SECS
    _mini_wake.set()


def _euvtech_project():
    for p in load_config():
        if isinstance(p, dict) and (project_tmux_session(p) == VPN_EUVTECH_SESSION
                                    or p.get("name") == VPN_EUVTECH_PROJECT):
            return p
    return None


def _open_euvtech_window(force=False):
    """Focus the VPN window if it's already open on this laptop, else open it.
    force=True always opens one (the tmux session has to be created)."""
    p = _euvtech_project()
    if not p:
        return False
    return focus_or_launch(p, "mini", force=force).get("ok", False)


def vpn_euvtech_connect():
    rc, out = _run_on("mini", _EUV_CONNECT, timeout=20)
    last = (out.strip().splitlines() or [""])[-1].strip()
    if rc != 0 or not last:
        return {"ok": False, "error": "couldn't reach the mini"}
    hint = "enter your sudo password in the VPN window"
    if last == "BUSY" or last.startswith("BUSY "):
        busy = last[5:].strip() or "something"
        return {"ok": False, "error": f"the VPN window is busy ({busy}), not a bare "
                                      "shell: check it and run euvtech-split yourself"}
    if last == "NOSESSION":
        if not _euvtech_project():
            return {"ok": False, "error": f"no launcher project {VPN_EUVTECH_PROJECT!r}"}
        ok = _open_euvtech_window(force=True)   # creates the session running euvtech-split
        _vpn_kick()
        return {"ok": ok, "started": "session", "hint": hint}
    if last == "SENT":
        ok = _open_euvtech_window()   # attach so the user can type the password
        _vpn_kick()
        return {"ok": ok, "started": "send-keys", "hint": hint}
    if last == "RUNNING":
        ok = _open_euvtech_window()
        _vpn_kick()
        return {"ok": ok, "started": None,
                "hint": "euvtech openvpn is already running; opened the VPN window"}
    return {"ok": False, "error": f"unexpected reply from the mini: {last[:80]}"}


def vpn_euvtech_disconnect():
    rc, out = _run_on("mini", _EUV_DISCONNECT, timeout=20)
    last = (out.strip().splitlines() or [""])[-1].strip()
    if rc != 0 or not last:
        return {"ok": False, "error": "couldn't reach the mini"}
    if last == "SENT":
        _vpn_kick()
        return {"ok": True, "hint": "sent Ctrl-C to the VPN window"}
    if last == "ELSEWHERE":
        return {"ok": False, "error": "euvtech openvpn isn't running in the "
                                      f"{VPN_EUVTECH_SESSION} window; stop it where it runs"}
    if last == "NOSESSION":
        return {"ok": False, "error": f"no {VPN_EUVTECH_SESSION} session on the mini"}
    return {"ok": False, "error": "euvtech openvpn isn't running"}


def vpn_cxro_restart():
    ok = launch_ghostty(
        "~", "#0f2a1d", ssh=MINI_SSH, title="VPN cxro restart",
        command="sudo launchctl kickstart -k system/com.rhmiyakawa.vpn-rose; echo done",
        tmux=False, transport="mosh", mosh_server=MOSH_SERVER_DEFAULT, oneshot=True)
    _vpn_kick()
    return {"ok": ok, "hint": "enter your sudo password in the cxro restart window"}


# ---- Move a project between laptop and mini ------------------------------------
_REDACT = re.compile(r"(//)[^/@\s]+@")
_move_lock = threading.Lock()


def _redact(text):
    return _REDACT.sub(r"\1***@", text or "")


_PREFLIGHT = r'''
p={q}
if [ ! -d "$p" ]; then echo "STATE missing"; echo PREFLIGHT-END; exit 0; fi
cd "$p" || {{ echo "STATE unreadable"; echo PREFLIGHT-END; exit 0; }}
if top=$(git rev-parse --show-toplevel 2>/dev/null); then
  if [ "$top" != "$(pwd -P)" ]; then echo "STATE subdir"; echo "TOP $top"; echo PREFLIGHT-END; exit 0; fi
  echo "STATE git"
  b=$(git symbolic-ref --short -q HEAD)
  echo "BRANCH $b"
  echo "HEAD $(git rev-parse --short HEAD 2>/dev/null)"
  echo "FULL $(git rev-parse HEAD 2>/dev/null)"
  r=$(git config "branch.$b.remote" 2>/dev/null); [ -z "$r" ] && r=origin
  echo "REMOTE $(git remote get-url "$r" 2>/dev/null)"
  git status --porcelain 2>/dev/null | sed 's/^/DIRTY /'
  if git rev-parse --abbrev-ref '@{{u}}' >/dev/null 2>&1; then
    echo "UPSTREAM $(git rev-parse --abbrev-ref '@{{u}}')"
    git log --oneline '@{{u}}..' 2>/dev/null | sed 's/^/AHEAD /'
  else echo "NOUPSTREAM"; fi
else echo "STATE plain"; fi
{extras}
echo "PREFLIGHT-END"
'''


def _preflight(host, path, extras=()):
    ex = "\n".join(f'[ -e {shlex.quote(e)} ] && echo "EXTRA {i}"'
                   for i, e in enumerate(extras))
    rc, out = _run_on(host, _PREFLIGHT.format(q=shlex.quote(path), extras=ex), timeout=40)
    info = {"ok": rc == 0 and "PREFLIGHT-END" in out, "state": None, "branch": "",
            "head": "", "full": "", "remote": "", "upstream": None, "dirty": [], "ahead": [],
            "extras": [], "top": "", "raw": ""}
    if not info["ok"]:
        info["raw"] = _redact(out.strip())[-800:]
        return info
    for line in out.splitlines():
        k, _, v = line.partition(" ")
        if k == "STATE":
            info["state"] = v
        elif k == "BRANCH":
            info["branch"] = v
        elif k == "HEAD":
            info["head"] = v
        elif k == "FULL":
            info["full"] = v.strip()
        elif k == "REMOTE":
            info["remote"] = v.strip()
        elif k == "DIRTY":
            info["dirty"].append(v)
        elif k == "UPSTREAM":
            info["upstream"] = v
        elif k == "AHEAD":
            info["ahead"].append(v)
        elif k == "EXTRA":
            try:
                info["extras"].append(extras[int(v)])
            except (ValueError, IndexError):
                pass
        elif k == "TOP":
            info["top"] = v
    return info


def _ensure_memory_unignored(key, path=CLAUDE_GITIGNORE):
    """Add `!/projects/<key>/` to ~/.claude/.gitignore (next to the hp3 line)
    unless present. Returns "added" / "present"."""
    line = f"!/projects/{key}/"
    with open(path) as f:
        lines = f.read().splitlines()
    if line in (l.strip() for l in lines):
        return "present"
    anchor = "!/projects/-Users-rhmiyakawa-Documents-Sites-Hooktheory-hp3/"
    idx = next((i for i, l in enumerate(lines) if l.strip() == anchor), None)
    if idx is None:   # fall back to after any other project un-ignore line
        idx = max((i for i, l in enumerate(lines) if l.startswith("!/projects/-")),
                  default=len(lines) - 1)
    lines.insert(idx + 1, line)
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    return "added"


def _rsync(src_host, dst_host, src, dst, timeout=900, args=()):
    """rsync -a src -> dst between the laptop and the mini (one side local).
    `args` adds options (e.g. -n -i, --from0 --files-from=…)."""
    def spec(host, pth):
        # Plain rsync: remote paths go through the remote shell, so quote them.
        return f"{MINI_SSH}:{shlex.quote(pth)}" if host == "mini" else pth
    return _run(["rsync", "-a", *args, "--exclude", ".DS_Store",
                 "-e", "ssh " + " ".join(SSH_OPTS),
                 spec(src_host, src), spec(dst_host, dst)], timeout=timeout)


# User-facing machine names (internal ids stay "local" / "mini").
HOST_LABEL = {"local": "Local", "mini": "Minerva"}


def _sync_extras(p):
    """Validated relative `sync_extra` paths of project `p`."""
    return [e.strip().strip("/") for e in (p.get("sync_extra") or [])
            if isinstance(e, str) and e.strip() and ".." not in e.split("/")
            and not e.strip().startswith("/")]


def _safe_rel(path):
    """A relative worktree path that's safe to copy / delete (never .git)."""
    if not path or path.startswith("/"):
        return False
    parts = path.split("/")
    return ".." not in parts and ".git" not in parts


# Working-tree changes of a git copy, NUL-separated: T<path> = copy (modified,
# staged or untracked-not-ignored, still present), D<path> = deleted.
_WT_CHANGES = r'''
cd {q} || exit 3
{{ git ls-files -m -o --exclude-standard -z
   git diff --cached --name-only --no-renames -z HEAD 2>/dev/null
   git ls-files -d -z; }} | while IFS= read -r -d '' f; do
  if [ -e "$f" ] || [ -L "$f" ]; then printf 'T%s\0' "$f"; else printf 'D%s\0' "$f"; fi
done
echo WT-END
'''


def _worktree_changes(host, path):
    """(ok, [paths to copy], [paths deleted]) for the git copy at `path`."""
    rc, out = _run_on(host, _WT_CHANGES.format(q=shlex.quote(path)), timeout=120)
    if rc != 0 or "WT-END" not in out:
        return False, [], []
    body = out[:out.rfind("WT-END")]
    copy, gone = [], []
    for rec in body.split("\0"):
        if len(rec) < 2 or rec[0] not in "TD":
            continue
        kind, f = rec[0], rec[1:]
        if not _safe_rel(f):
            continue
        target = copy if kind == "T" else gone
        if f not in target:
            target.append(f)
    gone = [f for f in gone if f not in copy]
    return True, copy, gone


def _rsync_items(out):
    """Meaningful --itemize-changes lines (drop dir-only attribute updates)."""
    items = []
    for line in out.splitlines():
        line = line.rstrip()
        if not line or line.startswith(".d") or line.startswith("cd+++++++ ./"):
            continue
        if re.match(r"^[<>ch.*][fdLDS][^ ]* ", line) or line.startswith("*deleting"):
            items.append(line)
    return items


def _git_head(host, path):
    rc, out = _run_on(host, f"cd {shlex.quote(path)} && git rev-parse HEAD")
    sha = out.strip().splitlines()[-1].strip() if rc == 0 and out.strip() else ""
    return sha if re.fullmatch(r"[0-9a-f]{7,64}", sha) else ""


def _transfer(p, src, to, step, plan, *, dry_run, include_uncommitted=False,
              allow_checkout=False):
    """Bring the `to` copy of project `p` up to date from the `src` copy.

    Shared by sync (this alone) and move (this + setup + memory + set home).
    Git repos: committed state via clone / pull --ff-only; with
    include_uncommitted also the source's working-tree changes (same branch
    and HEAD required, clean destination). Plain folders: rsync, no deletes.
    Logs through `step`, fills `plan`; returns True when everything worked
    (or, for a dry run, would be attempted)."""
    path = project_path(p)
    extras = _sync_extras(p)
    S, D = HOST_LABEL[src], HOST_LABEL[to]
    q = shlex.quote(path)
    plan.update({"from": src, "to": to, "path": path})

    # 1. The source copy.
    pre = _preflight(src, path, extras)
    if not pre["ok"]:
        return step(f"check {S} copy", False, "could not inspect it: " + pre["raw"])
    st = pre["state"]
    if st == "missing":
        return step(f"check {S} copy", False, f"{path} does not exist on {S}")
    if st == "subdir":
        return step(f"check {S} copy", False,
                    f"{path} is inside the git repo {pre['top']}; sync that repo instead")
    if st == "unreadable":
        return step(f"check {S} copy", False, f"can't cd into {path}")
    is_git = st == "git"
    pushed = is_git and pre["upstream"] is not None and not pre["ahead"]
    uncommitted = is_git and include_uncommitted
    plan["kind"] = ("git+uncommitted" if uncommitted else "git") if is_git else "folder"
    if is_git:
        plan.update(branch=pre["branch"], source_head=pre["head"])
        problems = []
        if not pre["branch"]:
            problems.append("detached HEAD")
        if not uncommitted:
            if pre["dirty"]:
                problems.append(f"{len(pre['dirty'])} uncommitted change(s): commit and "
                                "push them" + ("" if allow_checkout else
                                               ", or tick \"Include uncommitted changes\""))
            if pre["upstream"] is None:
                problems.append(f"branch {pre['branch'] or '?'} has no upstream")
            if pre["ahead"]:
                problems.append(f"{len(pre['ahead'])} unpushed commit(s): push them first")
            if not pre["remote"]:
                problems.append("no git remote")
        if problems:
            return step(f"check {S} copy", False, "; ".join(problems),
                        files=pre["dirty"][:200], commits=pre["ahead"][:100])
        if uncommitted:
            step(f"check {S} copy", True,
                 f"git, branch {pre['branch']} @ {pre['head']}, "
                 f"{len(pre['dirty'])} uncommitted change(s)"
                 + ("" if pushed else (f", {len(pre['ahead'])} unpushed commit(s)"
                                       if pre["ahead"] else ", no upstream")),
                 commits=pre["ahead"][:100])
        else:
            step(f"check {S} copy", True,
                 f"git repo clean, branch {pre['branch']} @ {pre['head']} "
                 f"pushed to {pre['upstream']}")
    else:
        step(f"check {S} copy", True, "not a git repo: will rsync the folder (no deletes)"
             + ("; \"include uncommitted\" doesn't apply" if include_uncommitted else ""))
    if extras:
        missing = [e for e in extras if e not in pre["extras"]]
        step("extra files", True,
             f"will copy: {', '.join(pre['extras']) or 'none'}"
             + (f"; not present: {', '.join(missing)}" if missing else ""))
        plan["extras"] = pre["extras"]

    # 2. The destination copy (read-only so far).
    dst = _preflight(to, path)
    if not dst["ok"]:
        return step(f"check {D} copy", False, "could not inspect it: " + dst["raw"])
    dstate = dst["state"]
    plan["dest_state"] = dstate
    action = None
    if is_git:
        if dstate == "missing":
            if not (pushed and pre["remote"]):
                return step(f"check {D} copy", False,
                            f"{path} doesn't exist on {D} and the {S} copy isn't pushed "
                            "(unpushed commits or no upstream): push first, then sync")
            action = "clone"
            plan_txt = f"missing: will git clone branch {pre['branch']}"
        elif dstate == "git":
            plan["dest_head"] = dst["head"]
            if dst["dirty"]:
                return step(f"check {D} copy", False,
                            f"the {D} copy has {len(dst['dirty'])} uncommitted change(s); "
                            f"commit or stash them on {D} first (or sync {D} → {S})",
                            files=dst["dirty"][:200])
            if dst["branch"] != pre["branch"]:
                if not allow_checkout:
                    return step(f"check {D} copy", False,
                                f"the {D} copy is on branch "
                                f"{dst['branch'] or '(detached HEAD)'} but the {S} copy is on "
                                f"{pre['branch']}; not checking out: switch branches on "
                                f"{D} yourself first")
            if dst["ahead"]:
                return step(f"check {D} copy", False,
                            f"the {D} copy has {len(dst['ahead'])} unpushed commit(s): push "
                            f"them from {D} (or sync {D} → {S}) first",
                            commits=dst["ahead"][:100])
            if uncommitted:
                if dst["full"] and dst["full"] == pre["full"]:
                    action = None
                    plan_txt = f"clean, same branch and HEAD {dst['head']}"
                else:
                    full = pre["full"]
                    rel = "UNKNOWN"
                    if full:
                        rc, out = _run_on(to, (
                            f"cd {q} && if git cat-file -e {full}^{{commit}} 2>/dev/null; then "
                            f"if git merge-base --is-ancestor HEAD {full}; then echo BEHIND; "
                            f"elif git merge-base --is-ancestor {full} HEAD; then echo AHEAD; "
                            f"else echo DIVERGED; fi; else echo UNKNOWN; fi"))
                        rel = (out.strip().splitlines() or ["UNKNOWN"])[-1]
                    if rel in ("AHEAD", "DIVERGED") or not pushed:
                        why = {"AHEAD": f"the {D} copy is at a newer commit ({dst['head']}) "
                                        f"than the {S} copy ({pre['head']}): pull on {S} "
                                        "first, or sync the other way",
                               "DIVERGED": f"the copies are on different commits ({S} "
                                           f"{pre['head']}, {D} {dst['head']}) that have "
                                           "diverged: reconcile them with git first"
                               }.get(rel, f"the copies are on different commits ({S} "
                                          f"{pre['head']}, {D} {dst['head']}) and the {S} "
                                          "copy isn't pushed: push its commits so the "
                                          f"{D} copy can fast-forward, then sync again")
                        return step(f"check {D} copy", False, "HEADs differ: " + why)
                    action = "ff"
                    plan_txt = (f"clean, same branch, @ {dst['head']}: will fetch and "
                                f"fast-forward to {pre['head']} first")
            else:
                switch = (f"; will check out {pre['branch']} (currently "
                          f"{dst['branch'] or 'detached HEAD'})"
                          if dst["branch"] != pre["branch"] else "")
                action = "pull"
                plan_txt = (f"clean clone @ {dst['head']}{switch}; will git pull --ff-only")
        else:
            return step(f"check {D} copy", False,
                        f"{path} exists on {D} but is not a git repo ({dstate})")
    else:
        if dstate == "git":
            return step(f"check {D} copy", False,
                        f"{path} on {D} is a git repo but the {S} copy isn't")
        plan_txt = ("missing: will create it and rsync" if dstate == "missing"
                    else "exists: will rsync over it (no deletes)")
    step(f"check {D} copy", True, plan_txt)
    plan["git_action"] = action

    # 3. What would be copied.
    copy, gone = [], []
    if uncommitted:
        ok, copy, gone = _worktree_changes(src, path)
        if not ok:
            return step("list uncommitted changes", False, f"couldn't list them on {S}")
        plan.update(copy=copy, delete=gone)
        step("uncommitted changes", True,
             (f"{len(copy)} modified/untracked file(s) to copy, {len(gone)} deletion(s)"
              if copy or gone else f"the {S} copy has none: only the commits sync"),
             files=copy[:500], deleted=gone[:500])
    if not is_git and dry_run:
        args = ["-n", "-i"]
        rc, out = _rsync(src, to, path + "/", path + "/", args=args, timeout=300)
        if rc != 0 and dstate != "missing":
            return step("rsync dry run", False, out.strip()[-1500:])
        items = _rsync_items(out) if rc == 0 else []
        plan["items"] = items
        step("would copy", True,
             (f"{len(items)} change(s)" if items else "nothing: already up to date")
                 if rc == 0 else "everything (new folder)", items=items[:1000])

    if dry_run:
        return True

    # 4. Bring the committed state over.
    if is_git:
        if action == "clone":
            parent = shlex.quote(os.path.dirname(path))
            rc, out = _run_on(to, f"mkdir -p {parent} && git clone -q --branch "
                                  f"{shlex.quote(pre['branch'])} "
                                  f"{shlex.quote(pre['remote'])} {q} 2>&1", timeout=900)
            if not step("git clone", rc == 0, out.strip()[-1500:] or "cloned"):
                return False
        elif action == "pull":
            br = shlex.quote(pre["branch"])
            checkout = (f"{{ [ \"$(git symbolic-ref --short -q HEAD)\" = {br} ] "
                        f"|| git checkout -q {br}; }} && " if allow_checkout else "")
            rc, out = _run_on(to, f"cd {q} && git fetch -q && {checkout}"
                                  "git pull -q --ff-only 2>&1", timeout=600)
            if not step("git pull --ff-only", rc == 0, out.strip()[-1500:] or "done"):
                return False
        elif action == "ff":
            full = pre["full"]
            rc, out = _run_on(to, f"cd {q} && git fetch -q && "
                                  f"git merge -q --ff-only {full} 2>&1", timeout=600)
            if not step(f"fast-forward to {pre['head']}", rc == 0 and bool(full),
                        out.strip()[-1500:] or "done"):
                return False
        rc, out = _run_on(to, f"cd {q} && git rev-parse --short HEAD")
        new = out.strip().splitlines()[-1].strip() if rc == 0 and out.strip() else "?"
        old = dst.get("head") or "(new clone)"
        plan["dest_head_after"] = new
        step(f"{D} HEAD", True,
             (f"{old} → {new}" if old != new else f"{new} (unchanged)")
             + ("" if new == pre["head"] else f"; {S} is at {pre['head']}"
                + ("" if uncommitted else " (it may be behind its upstream)")))
        if uncommitted:
            sfull, dfull = _git_head(src, path), _git_head(to, path)
            if not sfull or sfull != dfull:
                return step("same HEAD", False,
                            f"{S} {sfull[:9] or '?'} vs {D} {dfull[:9] or '?'}: refusing to "
                            "copy uncommitted changes onto a different commit")
            if copy:
                lst = tempfile.NamedTemporaryFile("wb", delete=False, suffix=".files")
                try:
                    lst.write(b"".join(f.encode("utf-8", "surrogateescape") + b"\0"
                                       for f in copy))
                    lst.close()
                    rc, out = _rsync(src, to, path + "/", path + "/", timeout=900,
                                     args=["-i", "--from0", f"--files-from={lst.name}"])
                finally:
                    try:
                        os.unlink(lst.name)
                    except OSError:
                        pass
                if not step("copy uncommitted files", rc == 0,
                            (f"{len(copy)} file(s)" if rc == 0 else out.strip()[-1500:]),
                            items=_rsync_items(out)[:1000] if rc == 0 else []):
                    return False
            if gone:
                script = f"cd {q} || exit 3\n" + "".join(
                    f"if git ls-files --error-unmatch -- {shlex.quote(f)} >/dev/null 2>&1; "
                    f"then rm -f -- {shlex.quote(f)} && echo deleted {shlex.quote(f)}; "
                    f"fi\n" for f in gone)
                rc, out = _run_on(to, script, timeout=120)
                if not step("replicate deletions", rc == 0,
                            out.strip()[-1500:] or "nothing to delete"):
                    return False
            rc, out = _run_on(to, f"cd {q} && git status --short")
            status = [l for l in out.splitlines() if l.strip()] if rc == 0 else []
            step(f"git status on {D}", rc == 0,
                 f"{len(status)} change(s)" if rc == 0 else out.strip()[-800:],
                 files=status[:500])
    else:
        if to == "mini":
            rc, out = _run_on("mini", f"mkdir -p {q}")
        else:
            os.makedirs(path, exist_ok=True)
            rc, out = 0, ""
        if not step("create destination", rc == 0, out.strip() or path):
            return False
        rc, out = _rsync(src, to, path + "/", path + "/", args=["-i"])
        items = _rsync_items(out)
        if not step("rsync folder", rc == 0,
                    (f"{len(items)} change(s)" if rc == 0 else out.strip()[-1500:]),
                    items=items[:1000]):
            return False

    # 5. Extra (gitignored) files.
    for e in pre["extras"]:
        sub = os.path.dirname(e)
        dparent = os.path.join(path, sub) if sub else path
        if to == "mini":
            _run_on("mini", f"mkdir -p {shlex.quote(dparent)}")
        else:
            os.makedirs(dparent, exist_ok=True)
        rc, out = _rsync(src, to, os.path.join(path, e), dparent + "/")
        step(f"copy {e}", rc == 0, out.strip()[-800:] or "copied")
    return all(e["ok"] for e in step.log)


def _refresh_dirty():
    """Re-poll the mini (and the dirty checks) now so the ⚠️ markers update."""
    try:
        _poll_mini_once(True)
    except Exception as e:
        print(f"dirty refresh error: {e}")
    _mini_wake.set()


def _logger(log):
    def step(title, ok=True, detail="", **extra):
        e = {"step": title, "ok": ok, "detail": _redact(detail)}
        for k, v in extra.items():
            if isinstance(v, list):
                v = [_redact(x) if isinstance(x, str) else x for x in v]
                if not v:
                    continue
            e[k] = v
        log.append(e)
        return ok
    step.log = log
    return step


def _check_pair(p, name, src, to, step):
    """Common checks for sync / move between the two machines."""
    if not p:
        return step("find project", False, f"no project named {name!r}")
    if _is_generic_remote(p):
        return step("check project", False, "generic ssh projects can't be synced or moved")
    if src not in HOSTS or to not in HOSTS or src == to:
        return step("check direction", False, f"bad direction {src!r} → {to!r}")
    hosts = project_hosts(p)
    if src not in hosts or to not in hosts:
        return step("check direction", False,
                    f"{name} is restricted to {', '.join(HOST_LABEL[h] for h in hosts)}")
    path = project_path(p)
    if path == HOME_DIR or path == "/":
        return step("check path", False, f"refusing to sync the whole directory {path}")
    return True


def sync_project(name, direction, include_uncommitted=False, dry_run=True):
    """Bring the other copy of a two-host project up to date (home unchanged)."""
    log, plan = [], {}
    step = _logger(log)

    def result(ok):
        return {"ok": bool(ok), "dry_run": dry_run, "name": name,
                "direction": direction, "log": log, "plan": plan}

    src, to = {"to_mini": ("local", "mini"), "to_local": ("mini", "local")}.get(
        direction, (None, None))
    p = find_project(name)
    if not _check_pair(p, name, src, to, step):
        return result(False)
    if not _move_lock.acquire(blocking=False):
        step("lock", False, "another sync or move is already running")
        return result(False)
    try:
        ok = _transfer(p, src, to, step, plan, dry_run=dry_run,
                       include_uncommitted=bool(include_uncommitted))
        if dry_run and ok:
            step("dry run", True, "nothing was changed")
    finally:
        _move_lock.release()
    if not dry_run:
        _refresh_dirty()
    return result(ok)


def move_project(name, to, dry_run=True, skip_memory_sync=False):
    """Sync the home copy to `to` (committed state only), then run setup,
    whitelist + sync Claude memory and make `to` the home."""
    log, plan = [], {}
    step = _logger(log)

    def result(ok):
        return {"ok": bool(ok), "dry_run": dry_run, "name": name, "to": to, "log": log,
                "plan": plan}

    p = find_project(name)
    src = project_home(p) if p else None
    if p and src == to:
        step("check destination", False,
             f"{name} already lives on {HOST_LABEL.get(to, to)}")
        return result(False)
    if not _check_pair(p, name, src, to, step):
        return result(False)
    path = project_path(p)
    D = HOST_LABEL[to]

    if not _move_lock.acquire(blocking=False):
        step("lock", False, "another sync or move is already running")
        return result(False)
    try:
        # Warn if a live session is still sitting in the source copy.
        if src == "mini":
            live = mini_sessions()["projects"].get(name, {})
            if live.get("live"):
                step("Minerva tmux session", True,
                     f"session {live['session']} is still running on Minerva "
                     f"({'claude running' if live.get('claude') else 'no claude'}); "
                     "it is left alone")
        # Move keeps its old behaviour of checking out the source's branch.
        if not _transfer(p, src, to, step, plan, dry_run=dry_run, allow_checkout=True):
            return result(False)
        q = shlex.quote(path)
        key = claude_memory_key(path)
        if dry_run:
            if p.get("setup"):
                step("plan: setup", True, f"will run on {D}: {p['setup']}")
            step("plan: claude memory", True, f"will ensure !/projects/{key}/ is synced")
            step("dry run", True, f"would set home → {D}")
            return result(True)

        # Setup command.
        if p.get("setup"):
            rc, out = _run_on(to, f"cd {q} && {p['setup']}", timeout=600)
            if rc == 124:
                step("setup", False, f"timed out after 10 min; run it manually: "
                                     f"cd {path} && {p['setup']}")
            else:
                step("setup", rc == 0, out.strip()[-2000:] or "done")

        # Claude memory sync.
        if skip_memory_sync:
            step("claude memory", True, "skipped (skip_memory_sync)")
        else:
            try:
                state = _ensure_memory_unignored(key)
                step("claude memory .gitignore", True, f"!/projects/{key}/ {state}")
            except OSError as e:
                step("claude memory .gitignore", False, str(e))
            rc, out = _run([CLAUDE_SYNC], timeout=120)
            step("sync.sh (Local)", rc == 0, out.strip()[-800:] or "synced")
            rc, out = _run_on("mini", "~/.claude/sync.sh", timeout=120)
            step("sync.sh (Minerva)", rc == 0, out.strip()[-800:] or "synced")

        # Flip home and save.
        cfg = load_config()
        for entry in cfg:
            if isinstance(entry, dict) and entry.get("name") == name:
                entry["home"] = to
                if (entry.get("ssh") or "").strip() == MINI_SSH:
                    entry["ssh"] = None
        save_config(cfg)
        step("set home", True, f"{name} now lives on {D}")
        ok = all(e["ok"] for e in log)
    finally:
        _move_lock.release()
    _refresh_dirty()
    return result(ok)


# Hammerspoon runs a tiny focus server on 127.0.0.1:8460 (see
# deploy/hammerspoon-cockpit.lua). We proxy to it so the browser can raise a
# Ghostty window by its (project-name) title without any cross-origin fuss.
HS_FOCUS_PORT = int(os.environ.get("AGENT_HS_FOCUS_PORT", "8460"))


_ssh_hostname_cache = {}


def _ssh_hostpart(target):
    return (target or "").strip().split("@", 1)[-1].split(":", 1)[0]


def _ssh_hostname(target):
    """Resolved HostName for an ssh target (via `ssh -G`), cached."""
    t = (target or "").strip()
    if not t:
        return ""
    if t not in _ssh_hostname_cache:
        host = _ssh_hostpart(t)
        try:
            out = subprocess.run(["ssh", "-G", host], capture_output=True,
                                 text=True, timeout=5).stdout
            for line in out.splitlines():
                if line.startswith("hostname "):
                    host = line.split(None, 1)[1].strip()
                    break
        except Exception:
            pass
        _ssh_hostname_cache[t] = host.lower()
    return _ssh_hostname_cache[t]


def host_window_titles():
    """machine name -> locked local window title, joined by ssh target: a
    launcher SSH project whose ssh points at the same box as the host entry.
    That project's name IS the window's locked --title, so remote cards can
    focus deterministically. Exact alias match first, then user@host host
    part, then the ~/.ssh/config-resolved HostName."""
    out = {}
    projects = [dict(p, ssh=(p.get("ssh") or (MINI_SSH if project_home(p) == "mini" else "")))
                for p in load_config()]
    projects = [p for p in projects if (p.get("ssh") or "").strip()]
    for h in cockpit_hosts():
        name = h.get("name", h["ssh"])
        target = (h.get("ssh") or "").strip()
        for p in projects:
            ps = p["ssh"].strip()
            if (ps == target
                    or _ssh_hostpart(ps).lower() == _ssh_hostpart(target).lower()
                    or (_ssh_hostname(ps) and _ssh_hostname(ps) == _ssh_hostname(target))):
                if p.get("name"):
                    out[name] = p["name"]
                break
    return out


def _host_ssh_target(mach):
    for h in cockpit_hosts():
        if h.get("name", h["ssh"]) == mach:
            return (h.get("ssh") or "").strip()
    return ""


def transcript_hint(cwd, sid):
    """Freshest AI task summary for a session, read straight from its Claude
    Code transcript (~/.claude/projects/<munged-cwd>/<sid>.jsonl). Claude Code
    retitles unlocked windows with exactly this text, so it's the strongest
    focus needle — and unlike the hook-delivered hint it can't go stale on a
    quiet session. Fully defensive; returns '' on any problem."""
    try:
        sid = re.sub(r"[^A-Za-z0-9-]", "", sid or "")
        cwd = (cwd or "").rstrip("/")
        if not sid or not cwd:
            return ""
        proj = re.sub(r"[^A-Za-z0-9-]", "-", cwd)
        path = os.path.expanduser(f"~/.claude/projects/{proj}/{sid}.jsonl")
        if not os.path.exists(path):
            return ""
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 131072))
            tail = f.read().decode("utf-8", "replace")
        hint = ""
        for line in tail.splitlines():
            if '"ai-title"' not in line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get("type") == "ai-title" and obj.get("aiTitle"):
                hint = " ".join(str(obj["aiTitle"]).split())[:120]
        return hint
    except Exception:
        return ""


def dismiss_session(sid):
    """Drop a session from the collector rosters so its card disappears. Uses
    the collectors' existing state:"ended" ingest path; broadcast to the local
    collector and every tunnel port — popping an unknown sid is a no-op and
    session ids are unique, so this is safe. If the session is actually alive,
    its next hook event re-ingests it and the card respawns (by design)."""
    if not sid:
        return {"ok": False, "error": "no sid"}
    ports = [LOCAL_COLLECTOR] + [
        int(h["local_port"]) for h in cockpit_hosts()
        if h.get("local_port") and not _tunnel_paused(h.get("name", h["ssh"]))]
    ok = False
    for port in ports:
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/ingest",
                data=json.dumps({"session_id": sid, "state": "ended"}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=1.0).read()
            ok = True
        except Exception:
            pass
    return {"ok": ok}


# ---- Existing-window lookup (Ghostty: one process per window) ---------------
# Every Launcher window is its own Ghostty process started with a LOCKED
# --title, so `ps` is the ground truth for "is that window already open":
#   /Applications/Ghostty.app/Contents/MacOS/ghostty --background=… --title=HP3 --working-directory=…
#   …/ghostty --background=… --title=VPN euvtech @mini -e mosh --server=… rm-mini -- /bin/zsh -lc …
# `ps` joins argv with spaces, so a title is delimited by the next ghostty
# --flag, by `-e` (everything after it is the command), or by the end.
_GHOSTTY_EXE_RE = re.compile(r"^(?:\S*/)?ghostty$")
_GHOSTTY_CMD_RE = re.compile(r"^(.*?/Contents/MacOS/ghostty|ghostty)(?: (.*))?$")
_TITLE_END_RE = re.compile(r"^(?:$| --[A-Za-z][\w-]*(?:=| |$)| -e(?: |$))")


def _ps_listing():
    # UTF-8 locale: under launchd's C locale, ps vis-encodes non-ASCII argv
    # ("·" → "M-BM-7") and "<name> · Minerva" titles would never match.
    # -ww: never truncate long command lines.
    try:
        env = dict(os.environ, LC_ALL="en_US.UTF-8", LANG="en_US.UTF-8")
        return subprocess.run(["ps", "-ww", "-axo", "pid=,command="], capture_output=True,
                              env=env, timeout=5).stdout.decode("utf-8", "replace")
    except Exception:
        return ""


def _ghostty_processes(ps_text):
    """[(pid, args-after-the-binary)] for every ghostty process in a
    `ps -axo pid=,command=` listing."""
    out = []
    for line in (ps_text or "").splitlines():
        m = re.match(r"^\s*(\d+)\s+(.*)$", line)
        if not m:
            continue
        c = _GHOSTTY_CMD_RE.match(m.group(2).rstrip())
        if c:
            out.append((int(m.group(1)), c.group(2) or ""))
    return out


def _args_have_title(args, title, fold=False):
    """True if ghostty args contain `--title=<title>` exactly, as a ghostty
    flag (before any `-e`), not as a prefix of a longer title."""
    if fold:
        args, title = args.lower(), title.lower()
    needle = "--title=" + title
    start = 0
    while True:
        i = args.find(needle, start)
        if i < 0:
            return False
        start = i + 1
        if i > 0 and args[i - 1] != " ":
            continue
        before = " " + args[:i]
        if " -e " in before:          # inside the -e command, not a ghostty flag
            continue
        if _TITLE_END_RE.match(args[i + len(needle):]):
            return True


_MINI_HOST_TOKENS = {"rm-mini", "minerva"}


def _window_host(args):
    """Where a launcher window's session runs, from its ghostty args:
    "mini" (an -e ssh/mosh command targeting Minerva), "remote" (ssh/mosh to
    any other host), or "local" (no remote -e command)."""
    i = (" " + args).find(" -e ")
    if i < 0:
        return "local"
    cmd = args[i + 3:].split()
    if not cmd or os.path.basename(cmd[0]) not in ("ssh", "mosh"):
        return "local"
    toks = {t.split("@", 1)[-1] for t in cmd[1:] if not t.startswith("-")}
    return "mini" if toks & _MINI_HOST_TOKENS else "remote"


def find_ghostty_pids(title, ps_text=None, host=None):
    """Pids of Ghostty processes launched with exactly --title=<title>
    (case-sensitive matches first, then case-insensitive ones). With `host`
    ("local"|"mini"), only windows whose session runs there: a Minerva card
    must never focus a same-titled laptop window, or vice versa."""
    if not title:
        return []
    procs = _ghostty_processes(_ps_listing() if ps_text is None else ps_text)
    if host in ("local", "mini"):
        procs = [(pid, a) for pid, a in procs if _window_host(a) == host]
    exact = [pid for pid, a in procs if _args_have_title(a, title)]
    folded = [pid for pid, a in procs
              if pid not in exact and _args_have_title(a, title, fold=True)]
    return exact + folded


def find_ghostty_pid(title, ps_text=None, host=None):
    pids = find_ghostty_pids(title, ps_text, host)
    return pids[0] if pids else None


def _is_ghostty_pid(pid):
    """Still alive and still a ghostty process (guards against pid reuse)."""
    try:
        pid = int(pid)
        if pid <= 1:
            return False
        out = subprocess.run(["ps", "-o", "comm=", "-p", str(pid)], capture_output=True,
                             text=True, timeout=3).stdout.strip()
        return bool(_GHOSTTY_EXE_RE.match(out))
    except Exception:
        return False


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except Exception:
        return False


def hs_focus(**params):
    """GET Hammerspoon's /focus with the given params. Never raises:
    {ok, method} from HS, or {ok: False, error, hs_unreachable: True}."""
    q = "&".join(f"{k}={quote(str(v))}" for k, v in params.items() if v not in (None, ""))
    try:
        url = f"http://127.0.0.1:{HS_FOCUS_PORT}/focus?{q}"
        with urllib.request.urlopen(url, timeout=3.0) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        return {"ok": False, "error": f"Hammerspoon unreachable ({e})", "hs_unreachable": True}


def focus_or_launch(p, host=None, force=False):
    """Launcher card click: focus the project's existing window on `host`
    (found by its exact --title in `ps`), else open a new one. `force` (⌥-click)
    always opens a new window. Raises ValueError for an impossible host."""
    kw = resolve_launch(p, host)
    res = {"ok": False, "title": kw.get("title") or ""}
    target = host or project_home(p)
    if target == "mini" and not _is_generic_remote(p):
        port_forward_kick(p)
    # Generic ssh remotes aren't "local"/"mini"; don't filter those by host.
    host_filter = None if _is_generic_remote(p) else target
    if not force:
        for t in window_title_candidates(p, host):
            pid = find_ghostty_pid(t, host=host_filter)
            if not pid:
                continue
            r = hs_focus(pid=pid)
            if r.get("ok"):
                return {"ok": True, "focused": True, "pid": pid, "title": t,
                        "method": r.get("method", "pid")}
            # Window exists but couldn't be raised: say why, then launch.
            res.update(existing_pid=pid,
                       focus_error=r.get("error") or "Hammerspoon couldn't focus the window",
                       hs_unreachable=bool(r.get("hs_unreachable")))
            break
    ok = launch_ghostty(**kw)
    res.update(ok=ok, launched=ok)
    return res


def _project_for_cwd(cwd):
    """Launcher project whose directory contains `cwd` (longest wins),
    ignoring catch-all projects rooted at ~ or /."""
    cwd = os.path.expanduser((cwd or "").rstrip("/"))
    best, blen = None, -1
    for p in load_config():
        if not isinstance(p, dict) or _is_generic_remote(p) or not p.get("directory"):
            continue
        d = project_path(p)
        if d in (HOME_DIR, "/"):
            continue
        if (cwd == d or cwd.startswith(d + "/")) and len(d) > blen:
            best, blen = p, len(d)
    return best


def _local_session(sid):
    data = fetch_collector(LOCAL_COLLECTOR) or {}
    for s in data.get("sessions", []):
        if s.get("session_id") == sid:
            return s
    return {}


def _is_mini_machine(mach):
    target = _host_ssh_target(mach)
    if not target:
        return False
    return target == MINI_SSH or _ssh_hostname(target) == _ssh_hostname(MINI_SSH)


def focus_window(title, alt="", hint="", sid="", cwd="", mach=""):
    """Focus the terminal window a Cockpit session lives in. Deterministic
    joins first, fuzzy title needles last:

    Local sessions (no `mach`):
      1. the session's Ghostty ancestor pid (recorded by emit.py), if that
         process is still alive and still ghostty;
      2. its tty, when Claude runs outside Ghostty (iTerm2 tab join);
      3. the cwd's launcher project → its Laptop window's exact --title (ps);
      4. Hammerspoon title needles: hint (fresh ai-title), title, alt.
    Remote sessions (`mach` = cockpit host name):
      1. on Minerva: cwd → launcher project → its Minerva window's exact
         --title on this laptop (ps);
      2. the host's launcher window (`title` = launch_title) by exact --title;
      3. needles title, alt, hint, then the interactive `ssh <target>` owner.
    Always returns JSON; broken HS → {ok: false}."""
    is_local = not mach
    tried = set()

    def via_pid(pid, how):
        if not pid or pid in tried or not _is_ghostty_pid(pid):
            return None
        tried.add(pid)
        r = hs_focus(pid=pid)
        if r.get("ok"):
            return dict(r, via=how, pid=pid)
        return None

    def via_titles(titles, how):
        for t in titles:
            for pid in find_ghostty_pids(t):
                r = via_pid(pid, how)
                if r:
                    return r
        return None

    if is_local:
        sess = _local_session(sid) if sid else {}
        r = via_pid(sess.get("ghostty_pid"), "ghostty_ancestor")
        if r:
            return r
        cpid, tty = sess.get("claude_pid"), (sess.get("tty") or "").strip()
        if cpid and tty and not sess.get("ghostty_pid") and _pid_alive(cpid):
            r = hs_focus(tty=tty)
            if r.get("ok"):
                return dict(r, via="tty")
        p = _project_for_cwd(cwd)
        if p and "local" in project_hosts(p):
            r = via_titles(window_title_candidates(p, "local"), "project_title")
            if r:
                return r
    else:
        if _is_mini_machine(mach):
            p = _project_for_cwd(cwd)
            if p and "mini" in project_hosts(p):
                r = via_titles(window_title_candidates(p, "mini"), "project_title")
                if r:
                    return r
        if title:
            r = via_titles([title], "launch_title")
            if r:
                return r

    fresh = transcript_hint(cwd, sid) if is_local else ""
    hint = fresh or hint
    ssh_target = _host_ssh_target(mach) if mach else ""
    if not (title or alt or hint or ssh_target):
        return {"ok": False, "error": "no window found"}
    # Needle priority. For LOCAL sessions the freshest ai-title (hint) is the
    # strongest needle: an unlocked window carries that exact title, while the
    # launcher title of a session cwd-joined to a broad DIRECTORY project could
    # match an unrelated locked window. Remote sessions keep title-first (their
    # locked host-window title), then the ssh-process discovery fallback.
    order = "hint,title,alt" if is_local else "title,alt,hint"
    r = hs_focus(title=title or "", alt=alt or "", hint=hint or "",
                 ssh=ssh_target or "", order=order)
    return dict(r, via="needles") if r.get("ok") else r


# ---- Rotating dark-theme background palettes --------------------------------
# The cockpit + info windows share one near-black base and a synthwave neon
# treatment; these variants only shift the neon pool + grid HUES (never the
# base), so every palette stays firmly "dark theme". A tiny head script rotates
# :root[data-bg] on each load (persisted in localStorage, shared across both
# windows since same-origin), so the look cycles over time. Injected into both
# HTML templates via the __BG_VARIANT_CSS__ / __BG_ROTATE_JS__ placeholders so
# the two pages can never drift out of sync.
#
# Default (:root) = synthwave, saturation nudged up a hair from the original.
BG_VARIANT_CSS = r"""
        :root{
            --bg-base: linear-gradient(180deg,#06040c 0%,#0a0616 52%,#06040c 100%);
            --bg-p1: rgba(255,45,149,.30);
            --bg-p2: rgba(150,50,245,.34);
            --bg-p3: rgba(0,225,255,.13);
            --bg-p4: rgba(190,55,230,.15);
            --bg-p5: rgba(0,225,255,.17);
            --bg-grid-h: rgba(255,45,149,.46);
            --bg-grid-v: rgba(0,225,255,.36);
        }
        :root[data-bg="emerald"]{
            --bg-p1: rgba(16,230,150,.28);  --bg-p2: rgba(20,180,255,.30);
            --bg-p3: rgba(60,255,185,.13);  --bg-p4: rgba(0,200,160,.16);
            --bg-p5: rgba(40,230,200,.18);
            --bg-grid-h: rgba(16,230,150,.44); --bg-grid-v: rgba(40,220,255,.34);
        }
        :root[data-bg="sunset"]{
            --bg-p1: rgba(255,110,40,.30);  --bg-p2: rgba(255,45,110,.30);
            --bg-p3: rgba(255,190,55,.13);  --bg-p4: rgba(255,90,60,.16);
            --bg-p5: rgba(255,160,45,.18);
            --bg-grid-h: rgba(255,120,40,.46); --bg-grid-v: rgba(255,60,120,.34);
        }
        :root[data-bg="azure"]{
            --bg-p1: rgba(40,120,255,.30);  --bg-p2: rgba(95,60,255,.32);
            --bg-p3: rgba(0,200,255,.14);   --bg-p4: rgba(60,140,255,.16);
            --bg-p5: rgba(0,185,255,.18);
            --bg-grid-h: rgba(60,140,255,.44); --bg-grid-v: rgba(0,210,255,.34);
        }
        :root[data-bg="crimson"]{
            --bg-p1: rgba(255,45,80,.30);   --bg-p2: rgba(220,40,140,.32);
            --bg-p3: rgba(255,90,95,.13);   --bg-p4: rgba(255,60,120,.16);
            --bg-p5: rgba(255,55,75,.18);
            --bg-grid-h: rgba(255,55,90,.46); --bg-grid-v: rgba(255,85,160,.34);
        }
        :root[data-bg="ultraviolet"]{
            --bg-p1: rgba(150,60,255,.32);  --bg-p2: rgba(110,55,240,.32);
            --bg-p3: rgba(185,95,255,.14);  --bg-p4: rgba(95,70,255,.16);
            --bg-p5: rgba(160,75,255,.18);
            --bg-grid-h: rgba(160,75,255,.46); --bg-grid-v: rgba(125,95,255,.34);
        }
"""

# Runs in <head> before paint so the chosen palette applies without a flash.
BG_ROTATE_JS = r"""
    <script>
    (function(){
        var VARIANTS = ['synthwave','emerald','sunset','azure','crimson','ultraviolet'];
        try {
            var k = 'cockpitBgIndex';
            var i = parseInt(localStorage.getItem(k) || '-1', 10);
            if (isNaN(i)) i = -1;
            i = (i + 1) % VARIANTS.length;
            localStorage.setItem(k, String(i));
            document.documentElement.setAttribute('data-bg', VARIANTS[i]);
        } catch (e) {
            document.documentElement.setAttribute('data-bg', 'synthwave');
        }
    })();
    </script>
"""


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Ghostty Launcher</title>
    __BG_ROTATE_JS__
    <!-- PWA / installable-app metadata (Agent Cockpit) -->
    <link rel="manifest" href="/manifest.webmanifest">
    <link rel="apple-touch-icon" href="/apple-touch-icon.png?v=__ICON_V__">
    <link rel="icon" type="image/png" sizes="192x192" href="/icon-192.png?v=__ICON_V__">
    <link rel="icon" href="/favicon.ico" sizes="any">
    <meta name="theme-color" content="#00e1ff">
    <meta name="apple-mobile-web-app-capable" content="yes">
    <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
    <meta name="apple-mobile-web-app-title" content="Agent Cockpit">
    <meta name="mobile-web-app-capable" content="yes">
    <meta name="application-name" content="Agent Cockpit">
    <style>
        __BG_VARIANT_CSS__
        * { box-sizing: border-box; margin: 0; padding: 0; }

        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            min-height: 100vh;
            color: #e2e8f0;
            padding: 2rem;
            /* Synthwave: near-black base with rotating neon pools (see BG_VARIANT_CSS). */
            background:
                radial-gradient(1050px 600px at 10% -6%, var(--bg-p1), transparent 60%),
                radial-gradient(1150px 660px at 94% -2%, var(--bg-p2), transparent 60%),
                radial-gradient(820px 640px at 16% 44%, var(--bg-p3), transparent 62%),
                radial-gradient(860px 680px at 90% 60%, var(--bg-p4), transparent 62%),
                radial-gradient(1000px 760px at 78% 114%, var(--bg-p5), transparent 58%),
                var(--bg-base);
            background-attachment: fixed;
        }
        /* Synthwave perspective grid receding to a glowing horizon near the
           bottom of the viewport. Fixed + purely CSS so the 1.5s re-render
           never touches it. */
        body::before {
            content:''; position:fixed; left:0; right:0; bottom:0; height:42vh; z-index:-2;
            pointer-events:none;
            background-image:
                linear-gradient(var(--bg-grid-h) 1px, transparent 1px),
                linear-gradient(90deg, var(--bg-grid-v) 1px, transparent 1px);
            background-size: 100% 34px, 3.2vw 100%;
            transform: perspective(320px) rotateX(64deg);
            transform-origin: bottom center;
            mask-image: linear-gradient(to top, #000 0%, rgba(0,0,0,.5) 45%, transparent 100%);
            -webkit-mask-image: linear-gradient(to top, #000 0%, rgba(0,0,0,.5) 45%, transparent 100%);
            opacity:.55;
        }
        /* Very faint CRT scanlines, fixed over the background. */
        body::after {
            content:''; position:fixed; inset:0; z-index:-1; pointer-events:none;
            background: repeating-linear-gradient(to bottom,
                rgba(255,255,255,.014) 0 1px, transparent 1px 3px);
        }

        /* Full-bleed: span the viewport (body's 2rem padding is the margin) so
           wide windows fit more cards per row; the auto-fill grid wraps rows. */
        .container { width: 100%; margin: 0 auto; position: relative; }

        /* No title text — just the tab strip, right-aligned, above the views. */
        header {
            display: flex;
            justify-content: flex-end;
            align-items: center;
            margin-bottom: 1.25rem;
        }

        .btn {
            padding: 0.6rem 1.2rem;
            border: none;
            border-radius: 8px;
            cursor: pointer;
            font-size: 0.9rem;
            font-weight: 500;
            transition: all 0.2s;
        }

        .btn-primary {
            background: #8b5cf6;
            color: white;
        }
        .btn-primary:hover { background: #7c3aed; }

        .btn-secondary {
            background: rgba(255,255,255,0.1);
            color: #e2e8f0;
        }
        .btn-secondary:hover { background: rgba(255,255,255,0.2); }

        .cards {
            display: grid;
            grid-template-columns: repeat(auto-fill, minmax(200px, 1fr));
            gap: 1.25rem;
        }

        .card {
            border-radius: 16px;
            padding: 1.5rem;
            cursor: pointer;
            transition: all 0.2s;
            border: 2px solid transparent;
            min-height: 160px;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            text-align: center;
            position: relative;
        }

        .card:hover {
            transform: translateY(-4px);
            border-color: rgba(255,255,255,0.3);
            box-shadow: 0 12px 40px rgba(0,0,0,0.4);
        }

        /* Drag-to-reorder for project cards */
        .card.dragging { opacity: 0.35; transform: none; }
        .card.drop-before { box-shadow: -6px 0 0 0 #8fd4a5; }
        .card.drop-after  { box-shadow:  6px 0 0 0 #8fd4a5; }

        .card-icon { font-size: 3rem; margin-bottom: 0.75rem; }
        .card-name { font-size: 1.1rem; font-weight: 600; margin-bottom: 0.25rem; }
        .card-path {
            font-size: 0.75rem;
            opacity: 0.7;
            word-break: break-all;
            max-width: 100%;
        }

        .card-edit {
            position: absolute;
            top: 8px;
            right: 8px;
            background: rgba(0,0,0,0.3);
            border: none;
            border-radius: 6px;
            padding: 4px 8px;
            cursor: pointer;
            opacity: 0;
            transition: opacity 0.2s;
            color: white;
            font-size: 0.8rem;
        }
        .card:hover .card-edit { opacity: 1; }
        .card-edit:hover { background: rgba(0,0,0,0.5); }

        /* Info button: top-LEFT twin of the edit button. Faintly visible even
           when not hovering so the info window is discoverable. */
        .card-info {
            position: absolute;
            top: 8px;
            left: 8px;
            background: rgba(0,0,0,0.3);
            border: none;
            border-radius: 6px;
            padding: 4px 9px;
            cursor: pointer;
            opacity: 0.35;
            transition: opacity 0.2s, background 0.2s;
            color: white;
            font-size: 0.9rem;
            line-height: 1;
        }
        .card:hover .card-info { opacity: 1; }
        .card-info:hover { background: rgba(0,0,0,0.5); }

        .add-card {
            background: rgba(255,255,255,0.05);
            border: 2px dashed rgba(255,255,255,0.2);
            color: rgba(255,255,255,0.5);
        }
        .add-card:hover {
            background: rgba(255,255,255,0.1);
            border-color: rgba(255,255,255,0.4);
            color: rgba(255,255,255,0.8);
        }
        .add-card .card-icon { font-size: 2.5rem; }

        /* Launcher: filter bar, per-area sections, host badges, live dots */
        .launcher-bar { display: flex; align-items: center; gap: 0.9rem; margin-bottom: 1.1rem; }
        .seg { display: inline-flex; background: rgba(255,255,255,0.06); border-radius: 999px; padding: 3px; }
        .seg button { background: none; border: none; color: #94a3b8; padding: 4px 13px;
                      border-radius: 999px; cursor: pointer; font-size: 0.8rem; }
        .seg button.active { background: rgba(255,255,255,0.16); color: #fff; }
        .mini-status { font-size: 0.75rem; color: #7c89a3; }
        /* VPN strip + per-card 🔐 chip + launch toast */
        .vpn-strip { display: inline-flex; gap: 0.9rem; align-items: center; font-size: 0.75rem; color: #94a3b8; }
        .vpn-item { display: inline-flex; gap: 0.35rem; align-items: center; }
        .vpn-item b { color: #cbd5e1; font-weight: 600; }
        .vdot { width: 8px; height: 8px; border-radius: 50%; border: 1.5px solid #64748b; display: inline-block; }
        .vdot.up { background: #4ade80; border-color: #4ade80; box-shadow: 0 0 6px #4ade80; }
        .vdot.down { border-color: #f87171; }
        .vdot.pending { border-color: #fbbf24; background: linear-gradient(90deg, #fbbf24 50%, transparent 50%);
                        box-shadow: 0 0 6px #fbbf24; animation: vpulse 1.4s ease-in-out infinite; }
        .vdot.unknown { opacity: 0.4; border-style: dotted; }
        @keyframes vpulse { 50% { opacity: 0.45; } }
        .vpn-btn { background: rgba(255,255,255,0.1); border: 1px solid rgba(255,255,255,0.18); color: #e2e8f0;
                   border-radius: 999px; font-size: 0.7rem; padding: 2px 10px; cursor: pointer; }
        .vpn-btn:hover { background: rgba(255,255,255,0.2); }
        .vpn-btn.primary { background: #b45309; border-color: #f59e0b; color: #fff; }
        .vpn-btn.primary:hover { background: #d97706; }
        .vpn-btn.quiet { background: none; border-color: transparent; color: #7c89a3; padding: 2px 4px; }
        .vpn-btn:disabled { opacity: 0.5; cursor: default; }
        .card-vpn { font-size: 0.66rem; line-height: 1.4; padding: 1px 6px; border-radius: 999px;
                    background: rgba(0,0,0,0.3); border: 1px solid rgba(148,163,184,0.5); }
        .card-fwd { font-size: 0.66rem; line-height: 1.4; padding: 1px 6px; border-radius: 999px;
                    border: 1px solid rgba(255,255,255,0.25); background: rgba(0,0,0,0.35); opacity: 0.6; }
        .card-fwd.ok { opacity: 1; border-color: #4ade80; box-shadow: 0 0 5px rgba(74,222,128,0.5); }
        .card-fwd.partial { opacity: 1; border-color: #fbbf24; }
        .card-fwd.bad { opacity: 1; border-color: #f87171; }
        #cards .card-fwd { font-size: 0.58rem; padding: 0 4px; }
        .card-vpn.ok { border-color: #4ade80; box-shadow: 0 0 5px rgba(74,222,128,0.5); }
        .card-vpn.bad { border-color: #fbbf24; background: rgba(180,83,9,0.45); }
        .vpn-toast { position: fixed; right: 1.2rem; bottom: 1.2rem; z-index: 90; max-width: 420px;
                     background: #1e293b; border: 1px solid #b45309; border-radius: 12px; padding: 0.8rem 1rem;
                     box-shadow: 0 12px 30px rgba(0,0,0,0.5); font-size: 0.82rem; color: #e2e8f0;
                     display: none; padding-right: 2rem; }
        .vpn-toast.show { display: block; }
        .vpn-toast .row { display: flex; gap: 0.5rem; align-items: center; margin-top: 0.5rem; flex-wrap: wrap; }
        .vpn-toast .x { position: absolute; top: 6px; right: 8px; background: none; border: none; color: #94a3b8; cursor: pointer; font-size: 0.9rem; }
        .vpn-toast .note { color: #94a3b8; font-size: 0.75rem; margin-top: 0.4rem; }
        .area-section { margin-bottom: 1.6rem; }
        .area-head { font-size: 0.7rem; letter-spacing: 0.14em; text-transform: uppercase;
                     color: #94a3b8; margin: 0 0 0.6rem 2px; font-weight: 600; }
        .area-head .n { opacity: 0.45; margin-left: 0.35rem; }
        .area-section.empty { display: none; }
        body.proj-dragging .area-section.empty { display: block; }
        .area-section.empty .cards { min-height: 70px; border: 2px dashed rgba(255,255,255,0.15); border-radius: 16px; }
        .cards.drop-zone { outline: 2px dashed #8fd4a5; outline-offset: 6px; border-radius: 16px; }
        .card.filtered { display: none; }
        /* Location badge: where the project lives. Own dark translucent backing
           so it reads on any card colour (incl. light ones). */
        .project-card { padding-bottom: 2.7rem; }
        .loc-badge { position: absolute; bottom: 8px; right: 8px; display: inline-flex; align-items: center;
                     gap: 5px; font-size: 0.72rem; line-height: 1; font-weight: 700; letter-spacing: 0.12em;
                     padding: 5px 10px 5px 8px; border-radius: 999px; white-space: nowrap;
                     max-width: 62%; overflow: hidden; text-overflow: ellipsis;
                     background: rgba(12,14,22,0.66); -webkit-backdrop-filter: blur(3px); backdrop-filter: blur(3px); }
        .loc-badge .em { font-size: 0.85rem; letter-spacing: 0; margin-right: 2px; }
        .loc-badge.minerva { color: #dbe6f5; border: 1px solid #9fb4d0;
                            box-shadow: 0 0 9px rgba(159,180,208,0.45), inset 0 0 6px rgba(159,180,208,0.18);
                            text-shadow: 0 0 6px rgba(159,180,208,0.4); }
        .loc-badge.laptop { color: #cbd5e1; border: 1px solid rgba(203,213,225,0.28); font-weight: 600; }
        .loc-badge.remote { color: #cbd5e1; border: 1px solid rgba(203,213,225,0.28); font-weight: 500;
                            letter-spacing: 0.02em; }
        /* Minerva-home cards: a thin silver/steel-blue inner frame with a brighter corner. */
        .project-card.home-minerva::after { content: ''; position: absolute; inset: 5px; border-radius: 12px;
                            border: 1px solid rgba(159,180,208,0.55); pointer-events: none;
                            box-shadow: inset 0 0 0 1px rgba(10,20,40,0.28), 0 0 0 1px rgba(10,20,40,0.22); }
        .project-card.home-minerva::before { content: ''; position: absolute; right: 5px; top: 5px;
                            width: 30px; height: 30px; border-right: 2px solid #9fb4d0; border-top: 2px solid #9fb4d0;
                            border-top-right-radius: 12px; pointer-events: none; opacity: 0.85; }
                .card-actions { display: flex; gap: 6px; margin-top: 0.6rem; justify-content: center; }
        .card-actions .card-alt { margin-top: 0; }
        .card-sync { font-weight: 700; padding: 3px 9px !important; }
        .card-warn { cursor: pointer; }
        .vpn-strip .vpn-pre { color: #9fb4d0; font-weight: 600; letter-spacing: 0.02em; }
        /* Sync dialog */
        .sync-modal { max-width: 520px; }
        .sync-modal h2 { margin-bottom: 0.4rem; }
        .sync-sub { color: #94a3b8; font-size: 0.8rem; margin-bottom: 1rem; }
        .sync-dir { display: flex; margin-bottom: 0.9rem; }
        .sync-dir button { flex: 1; padding: 7px 10px; font-size: 0.82rem; }
        .sync-opt { display: flex; gap: .5rem; align-items: center; font-size: 0.85rem; color: #cbd5e1; margin-bottom: 0.3rem; }
        .sync-note { color: #7c89a3; font-size: 0.72rem; margin-bottom: 0.8rem; }
        .sync-btns { display: flex; gap: 0.5rem; align-items: center; }
        .sync-btns .btn { white-space: nowrap; }
        .sync-btns .spacer { flex: 1; }
        .btn-link { background: none; border: none; color: #9fb4d0; cursor: pointer; font-size: 0.82rem; padding: 0.4rem; }
        .btn-link:hover { text-decoration: underline; }
        .move-log details summary { cursor: pointer; }
        .move-log .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.72rem; color: #cbd5e1; white-space: pre; }
        .card-status { position: absolute; bottom: 9px; left: 10px; display: flex; gap: 6px; align-items: center; }
        .card-live { width: 9px; height: 9px; border-radius: 50%; border: 1.5px solid currentColor; opacity: 0.8; }
        .card-live.on { background: #4ade80; border-color: #4ade80; box-shadow: 0 0 6px #4ade80; opacity: 1; }
        .card-live.unknown { opacity: 0.3; border-style: dotted; }
        .card-warn { font-size: 0.8rem; line-height: 1; }
        .card-alt { margin-top: 0.6rem; background: rgba(0,0,0,0.3); border: none; color: inherit;
                    border-radius: 999px; font-size: 0.7rem; padding: 3px 10px; cursor: pointer;
                    opacity: 0; transition: opacity 0.2s; }
        .card:hover .card-alt { opacity: 0.9; }
        .card-alt:hover { background: rgba(0,0,0,0.5); opacity: 1; }
        .form-group select { width: 100%; padding: 0.7rem 1rem; border: 1px solid #334155; border-radius: 8px;
                             background: #0f172a; color: #e2e8f0; font-size: 1rem; }
        .form-row { display: flex; gap: 0.75rem; }
        .form-row .form-group { flex: 1; }
        .move-log { margin-top: 0.75rem; font-size: 0.78rem; max-height: 260px; overflow-y: auto;
                    background: #0f172a; border-radius: 8px; padding: 0.6rem 0.75rem; }
        .move-log:empty { display: none; }

        /* ---- Launcher: two columns, Minerva | Local ----------------------
           Each project appears once, in its home column, grouped into compact
           area rows. Tiles are small (icon + name); secondary actions live in
           a hover row. Under 900px the columns stack, Minerva on top. */
        .lcols { display: grid; grid-template-columns: 1fr 1fr; gap: 1.1rem; align-items: start; }
        .lcol { background: rgba(10,10,22,0.42); border: 1px solid rgba(255,255,255,0.08);
                border-radius: 14px; padding: 0.55rem 0.7rem 0.7rem; min-width: 0;
                transition: border-color .15s, box-shadow .15s; }
        .lcol[data-host="mini"] { border-color: rgba(159,180,208,0.28);
                box-shadow: inset 0 0 0 1px rgba(10,20,40,0.25), 0 0 18px rgba(159,180,208,0.07); }
        .lcol.drop-move { border-color: #fbbf24; box-shadow: 0 0 0 2px rgba(251,191,36,0.55), 0 0 24px rgba(251,191,36,0.25); }
        .lcol.drop-move::after { content: attr(data-move-hint); display: block; text-align: center;
                font-size: 0.75rem; color: #fbbf24; padding-top: 0.4rem; }
        .lcol-head { display: flex; align-items: center; gap: 0.6rem; flex-wrap: wrap;
                     min-height: 30px; margin-bottom: 0.35rem; }
        .lcol-title { font-size: 0.95rem; font-weight: 700; color: #e2e8f0; letter-spacing: 0.02em; white-space: nowrap; }
        .lcol[data-host="mini"] .lcol-title { color: #dbe6f5; text-shadow: 0 0 8px rgba(159,180,208,0.45); }
        .lcol-head .n { font-size: 0.72rem; color: #64748b; font-weight: 600; }
        .lcol-head .spacer { flex: 1; }
        .lcol-add { background: rgba(255,255,255,0.07); border: 1px dashed rgba(255,255,255,0.22);
                    color: #94a3b8; border-radius: 999px; font-size: 0.72rem; padding: 2px 9px; cursor: pointer; }
        .lcol-add:hover { color: #fff; border-color: rgba(255,255,255,0.45); }
        .lcol-portal { display: flex; align-items: center; gap: 0.75rem; flex-wrap: wrap; width: 100%;
                       font-size: 0.72rem; padding: 0.3rem 0.5rem; border-radius: 9px;
                       background: rgba(159,180,208,0.07); margin-bottom: 0.1rem; }
        .lcol-portal .reach { width: 8px; height: 8px; border-radius: 50%; display: inline-block;
                              border: 1.5px solid #64748b; margin-right: 4px; vertical-align: -1px; }
        .lcol-portal .reach.up { background: #4ade80; border-color: #4ade80; box-shadow: 0 0 6px #4ade80; }
        .lcol-portal .reach.down { border-color: #f87171; }
        .lcol-portal .vpn-strip { gap: 0.7rem; font-size: 0.72rem; flex-wrap: wrap; }
        .arow { display: flex; gap: 0.5rem; align-items: stretch; padding: 0.3rem 0;
                border-top: 1px solid rgba(255,255,255,0.05); }
        .lcol-head + .arow { border-top: none; }
        .arow-label { flex: 0 0 78px; font-size: 0.6rem; letter-spacing: 0.08em; overflow: hidden; text-transform: uppercase;
                      color: #7c89a3; font-weight: 700; padding-top: 0.45rem; line-height: 1.25; }
        .arow-label .n { display: block; opacity: 0.55; letter-spacing: 0.04em; margin-top: 2px; }
        .arow.empty { display: none; }
        .arow.empty.pad { display: flex; }
        .arow.empty.pad .arow-label { visibility: hidden; }
        body:not(.proj-dragging) .arow.empty.pad .cards { border: none; }
        .lcol-head { align-content: flex-start; }
        body.drag-host-local .lcol[data-host="local"] .arow.empty,
        body.drag-host-mini .lcol[data-host="mini"] .arow.empty { display: flex; }
        #cards .cards { flex: 1; min-width: 0; display: grid; gap: 0.5rem;
                        grid-template-columns: repeat(auto-fill, minmax(138px, 1fr)); min-height: 40px;
                        border-radius: 12px; }
        .arow.empty .cards { border: 2px dashed rgba(255,255,255,0.14); }
        #cards .card { min-height: 124px; padding: 0.8rem 0.5rem 0.6rem; border-radius: 12px; border-width: 1.5px; }
        #cards .card:hover { transform: translateY(-2px); box-shadow: 0 8px 22px rgba(0,0,0,0.45); }
        #cards .card-icon { font-size: 2.3rem; margin-bottom: 0.4rem; line-height: 1.1; }
        #cards .card-name { font-size: 0.92rem; font-weight: 650; line-height: 1.2; margin: 0;
                            display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
                            overflow: hidden; word-break: break-word; }
        #cards .project-card { padding-bottom: 0.5rem; }
        #cards .card-status { top: 5px; left: 6px; bottom: auto; gap: 4px; }
        #cards .card-live { width: 8px; height: 8px; }
        #cards .card-vpn { font-size: 0.58rem; padding: 0 4px; }
        #cards .card-warn { font-size: 0.72rem; }
        .card-mark { position: absolute; top: 4px; right: 6px; font-size: 0.58rem; font-weight: 700;
                     letter-spacing: 0.06em; padding: 1px 5px; border-radius: 999px; opacity: 0.85;
                     background: rgba(12,14,22,0.6); color: #cbd5e1; border: 1px solid rgba(203,213,225,0.25); }
        .card-mark.home { opacity: 0.6; font-size: 0.55rem; }
        .card-mark.other { letter-spacing: 0; padding: 0 4px; font-size: 0.62rem; opacity: 0.55; }
        .card-hover { position: absolute; left: 0; right: 0; bottom: 0; display: flex; gap: 3px;
                      justify-content: center; padding: 4px 3px 4px; border-radius: 0 0 10px 10px;
                      background: linear-gradient(to top, rgba(0,0,0,0.72), rgba(0,0,0,0.35) 70%, transparent);
                      opacity: 0; pointer-events: none; transition: opacity .12s; }
        #cards .card:hover .card-hover { opacity: 1; pointer-events: auto; }
        .card-hover button { background: rgba(255,255,255,0.14); border: none; color: #fff; cursor: pointer;
                             border-radius: 6px; font-size: 0.68rem; line-height: 1; padding: 4px 6px; white-space: nowrap; }
        .card-hover button:hover { background: rgba(255,255,255,0.32); }
        #cards .card.flash { animation: cardflash .7s ease-out; }
        @keyframes cardflash { 0% { box-shadow: 0 0 0 3px #fff, 0 0 22px rgba(255,255,255,0.7); }
                               100% { box-shadow: 0 0 0 0 transparent; } }
        .lcols-empty { grid-column: 1 / -1; }
        @media (max-width: 900px) {
            .lcols { grid-template-columns: 1fr; }
            .lcol[data-host="mini"] { order: -1; }
        }
        .move-log .ms { margin: 0.2rem 0; white-space: pre-wrap; word-break: break-word; }
        .move-log .ms.bad { color: #fca5a5; }
        .move-log .ms b { color: #e2e8f0; }
        .move-log details { margin: 0.15rem 0 0.3rem 1.2rem; color: #94a3b8; }
        details.adv summary { cursor: pointer; color: #94a3b8; font-size: 0.85rem; margin-bottom: 0.75rem; }

        /* Modal */
        .modal-overlay {
            display: none;
            position: fixed;
            inset: 0;
            background: rgba(0,0,0,0.7);
            backdrop-filter: blur(4px);
            z-index: 100;
            align-items: center;
            justify-content: center;
        }
        .modal-overlay.active { display: flex; }

        .modal {
            background: #1e293b;
            border-radius: 16px;
            padding: 2rem;
            width: 90%;
            max-width: 450px;
            max-height: 92vh;
            overflow-y: auto;
            box-shadow: 0 25px 50px rgba(0,0,0,0.5);
        }

        .modal h2 { margin-bottom: 1.5rem; font-size: 1.25rem; }

        .form-group { margin-bottom: 1.25rem; }
        .form-group label {
            display: block;
            margin-bottom: 0.5rem;
            font-size: 0.875rem;
            font-weight: 500;
            color: #94a3b8;
        }

        .form-group input[type="text"] {
            width: 100%;
            padding: 0.75rem 1rem;
            border: 1px solid #334155;
            border-radius: 8px;
            background: #0f172a;
            color: #e2e8f0;
            font-size: 1rem;
        }
        .form-group input:focus {
            outline: none;
            border-color: #8b5cf6;
        }

        .color-input-wrapper {
            display: flex;
            gap: 0.75rem;
            align-items: center;
        }

        .color-input-wrapper input[type="color"] {
            width: 50px;
            height: 42px;
            border: none;
            border-radius: 8px;
            cursor: pointer;
            background: none;
        }

        .color-input-wrapper input[type="text"] {
            flex: 1;
        }

        .modal-actions {
            display: flex;
            gap: 0.75rem;
            justify-content: flex-end;
            margin-top: 1.5rem;
        }

        .btn-danger {
            background: #dc2626;
            color: white;
            margin-right: auto;
        }
        .btn-danger:hover { background: #b91c1c; }

        .empty-state {
            text-align: center;
            padding: 4rem 2rem;
            color: #64748b;
        }
        .empty-state p { margin-bottom: 1rem; }

        /* Tabs */
        .tabs { display: flex; gap: 0.5rem; }
        .tab {
            padding: 0.5rem 1.1rem;
            border: none;
            border-radius: 8px;
            cursor: pointer;
            font-size: 0.9rem;
            font-weight: 500;
            background: rgba(255,255,255,0.08);
            color: #94a3b8;
            transition: all 0.2s;
        }
        .tab:hover { background: rgba(255,255,255,0.15); color: #e2e8f0; }
        .tab.active { background: linear-gradient(135deg,#ff2d95,#8b5cf6); color: white;
                      box-shadow: 0 0 18px -3px rgba(255,45,149,.55); }

        /* Status view */
        .status-bar {
            display: flex;
            align-items: center;
            justify-content: flex-end;
            gap: 0.75rem;
            margin-bottom: 1rem;
        }
        .status-updated { font-size: 0.75rem; color: #64748b; }
        .status-refresh { font-size: 0.8rem; padding: 0.45rem 0.9rem; }
        .status-refresh.spinning { opacity: 0.6; pointer-events: none; }
        .status-layout {
            display: flex;
            flex-direction: column;
            gap: 1.25rem;
        }
        .status-list {
            display: flex;
            flex-direction: row;
            flex-wrap: wrap;
            gap: 0.6rem;
            padding-bottom: 1.25rem;
            border-bottom: 1px solid rgba(255,255,255,0.08);
        }
        .status-item {
            display: flex;
            align-items: center;
            gap: 0.5rem;
            padding: 0.55rem 0.95rem;
            border-radius: 999px;
            cursor: pointer;
            background: rgba(255,255,255,0.05);
            border: 1px solid transparent;
            transition: all 0.15s;
            white-space: nowrap;
        }
        .status-item:hover { background: rgba(255,255,255,0.1); }
        .status-item.active { background: rgba(139,92,246,0.18); border-color: #8b5cf6; }
        .status-item .glyph { font-size: 0.85rem; }
        .status-item .si-name { font-weight: 600; font-size: 0.9rem; }
        .status-item .si-age { font-size: 0.68rem; opacity: 0.55; }

        .status-detail {
            background: rgba(255,255,255,0.04);
            border: 1px solid rgba(255,255,255,0.08);
            border-radius: 14px;
            padding: 1.75rem;
            min-height: 300px;
        }
        .status-empty { color: #64748b; text-align: center; padding: 3rem 1rem; }
        .sd-head { display: flex; align-items: center; gap: 0.6rem; margin-bottom: 0.5rem; }
        .sd-head h2 { font-size: 1.4rem; }
        .sd-badge {
            font-size: 0.7rem;
            font-weight: 600;
            text-transform: uppercase;
            letter-spacing: 0.05em;
            padding: 0.2rem 0.6rem;
            border-radius: 999px;
        }
        .sd-meta {
            font-size: 0.78rem;
            color: #94a3b8;
            font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
            margin-bottom: 1.25rem;
            word-break: break-all;
        }
        .sd-fields { display: flex; flex-direction: column; gap: 0.75rem; margin-bottom: 1.5rem; }
        .sd-field { display: grid; grid-template-columns: 70px 1fr; gap: 0.75rem; }
        .sd-field .k { font-size: 0.75rem; color: #64748b; text-transform: uppercase; padding-top: 2px; }
        .sd-field .v { font-size: 0.95rem; }
        .sd-details {
            border-top: 1px solid rgba(255,255,255,0.08);
            padding-top: 1.25rem;
            font-size: 0.9rem;
            line-height: 1.6;
            color: #cbd5e1;
        }
        .sd-details code {
            background: rgba(0,0,0,0.35);
            padding: 0.1rem 0.35rem;
            border-radius: 5px;
            font-size: 0.85em;
            font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
        }
        .sd-details strong { color: #e2e8f0; }
        .sd-launch { margin-top: 1.5rem; }

        /* Status history */
        .sd-hist-head {
            margin-top: 1.5rem;
            padding-top: 1rem;
            border-top: 1px solid rgba(255,255,255,0.08);
            font-size: 0.72rem;
            text-transform: uppercase;
            letter-spacing: 0.05em;
            color: #64748b;
            margin-bottom: 0.6rem;
        }
        .sd-hist-item {
            background: rgba(255,255,255,0.03);
            border: 1px solid rgba(255,255,255,0.06);
            border-radius: 8px;
            margin-bottom: 0.4rem;
            padding: 0.5rem 0.75rem;
        }
        .sd-hist-item summary {
            cursor: pointer;
            display: flex;
            gap: 0.6rem;
            align-items: center;
            font-size: 0.85rem;
            list-style: none;
        }
        .sd-hist-item summary::-webkit-details-marker { display: none; }
        .sd-hist-item summary:hover { color: #fff; }
        .sd-hist-when { color: #94a3b8; font-size: 0.72rem; white-space: nowrap; }
        .sd-hist-focus { color: #cbd5e1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .sd-hist-body {
            margin-top: 0.6rem;
            padding-top: 0.6rem;
            border-top: 1px solid rgba(255,255,255,0.06);
            font-size: 0.85rem;
            color: #cbd5e1;
        }
        .sd-hist-line { margin-bottom: 0.3rem; }
        .sd-hist-line .k {
            color: #64748b;
            text-transform: uppercase;
            font-size: 0.7rem;
            margin-right: 0.4rem;
        }
        .sd-hist-details { margin-top: 0.5rem; line-height: 1.55; }
        .sd-hist-details code {
            background: rgba(0,0,0,0.35);
            padding: 0.1rem 0.35rem;
            border-radius: 5px;
            font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
            font-size: 0.85em;
        }

        /* ---- Storybook (git-history timeline) ---- */
        .sb-bar {
            display: flex; align-items: center; gap: 0.75rem; margin-bottom: 1.1rem;
        }
        .sb-title { font-size: 1.05rem; font-weight: 600; color: #e2e8f0; }
        .sb-back { font-size: 0.8rem; padding: 0.4rem 0.85rem; }
        .sb-overview {
            display: grid;
            grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
            gap: 0.75rem;
        }
        .sb-card {
            display: flex; align-items: center; gap: 0.85rem;
            padding: 0.9rem 1.1rem;
            background: rgba(255,255,255,0.04);
            border: 1px solid rgba(255,255,255,0.08);
            border-radius: 12px;
            cursor: pointer;
            transition: all 0.15s;
        }
        .sb-card:hover {
            background: rgba(255,255,255,0.08);
            border-color: #8b5cf6;
            transform: translateY(-1px);
            box-shadow: 0 6px 20px -8px rgba(139,92,246,0.5);
        }
        .sb-card .sb-icon {
            font-size: 1.5rem; width: 2.2rem; height: 2.2rem;
            display: flex; align-items: center; justify-content: center;
            border-radius: 10px; flex-shrink: 0;
        }
        .sb-card .sb-body { min-width: 0; flex: 1; }
        .sb-card .sb-name {
            font-weight: 700; font-size: 0.98rem; margin-bottom: 0.15rem;
            white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
        }
        .sb-card .sb-last {
            font-size: 0.8rem; color: #94a3b8;
            white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
        }
        .sb-card .sb-when {
            font-size: 0.72rem; color: #64748b; white-space: nowrap; flex-shrink: 0;
            font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
        }
        .sb-card .sb-nocommit { font-size: 0.8rem; color: #475569; font-style: italic; }

        /* Timeline */
        .sb-timeline { display: flex; flex-direction: column; gap: 0.7rem; }
        .sb-commit {
            background: rgba(255,255,255,0.03);
            border: 1px solid rgba(255,255,255,0.07);
            border-left: 3px solid #8b5cf6;
            border-radius: 10px;
            padding: 0.85rem 1.1rem;
        }
        .sb-commit .sb-c-top {
            display: flex; align-items: center; gap: 0.65rem;
            font-size: 0.72rem; color: #94a3b8; margin-bottom: 0.4rem;
            flex-wrap: wrap;
        }
        .sb-commit .sb-c-sha {
            font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
            color: #c4b5fd; background: rgba(139,92,246,0.14);
            padding: 0.1rem 0.4rem; border-radius: 5px;
        }
        .sb-commit .sb-c-when { color: #cbd5e1; }
        .sb-commit .sb-c-author { color: #64748b; }
        .sb-commit .sb-c-stat {
            font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
            font-size: 0.7rem;
        }
        .sb-commit .sb-c-stat .add { color: #4ade80; }
        .sb-commit .sb-c-stat .del { color: #f87171; }
        .sb-commit .sb-c-stat .files { color: #64748b; }
        .sb-commit .sb-c-subject {
            font-size: 0.95rem; color: #e2e8f0; font-weight: 500; line-height: 1.4;
        }
        .sb-commit .sb-c-body {
            margin-top: 0.5rem; font-size: 0.82rem; color: #94a3b8;
            line-height: 1.5; white-space: pre-wrap; word-break: break-word;
            border-top: 1px solid rgba(255,255,255,0.05); padding-top: 0.5rem;
        }
        /* Phase 2 — AI narrative slot (lazy Haiku summaries). */
        .sb-commit .sb-c-summary {
            margin-top: 0.55rem; font-size: 0.8rem;
        }
        /* Pending / loading / error keep the subtle italic + sparkle. */
        .sb-commit .sb-c-summary.pending,
        .sb-commit .sb-c-summary.loading,
        .sb-commit .sb-c-summary.error {
            color: #64748b; font-style: italic;
            display: flex; align-items: center; gap: 0.4rem;
        }
        .sb-commit .sb-c-summary.pending::before,
        .sb-commit .sb-c-summary.loading::before {
            content: "✨"; opacity: 0.5; font-style: normal;
        }
        .sb-commit .sb-c-summary.loading { color: #a78bfa; }
        .sb-commit .sb-c-summary.loading::before {
            opacity: 0.9; animation: sb-twinkle 1.1s ease-in-out infinite;
        }
        @keyframes sb-twinkle { 0%,100% { opacity: 0.3; } 50% { opacity: 1; } }
        .sb-commit .sb-c-summary.error::before {
            content: "⚠"; opacity: 0.6; font-style: normal;
        }
        /* Done — real summary, readable prose + bullets. */
        .sb-commit .sb-c-summary.done {
            color: #cbd5e1; font-style: normal; line-height: 1.5;
            border-top: 1px solid rgba(139,92,246,0.18);
            padding-top: 0.5rem;
        }
        .sb-commit .sb-c-summary.done p { margin: 0 0 0.35rem 0; }
        .sb-commit .sb-c-summary.done p:last-child { margin-bottom: 0; }
        .sb-commit .sb-c-summary.done ul {
            margin: 0.15rem 0 0 0; padding-left: 1.15rem;
        }
        .sb-commit .sb-c-summary.done li { margin: 0.12rem 0; color: #b4c0d3; }
        .sb-commit .sb-c-summary.done code {
            font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
            font-size: 0.75rem; background: rgba(139,92,246,0.14);
            color: #c4b5fd; padding: 0.05rem 0.3rem; border-radius: 4px;
        }
        .sb-commit .sb-c-summary.done strong { color: #e2e8f0; }
        .sb-loadmore {
            align-self: center; margin-top: 0.4rem;
            font-size: 0.82rem; padding: 0.5rem 1.3rem;
        }
        .sb-empty { color: #64748b; text-align: center; padding: 3rem 1rem; }

        /* ---- Cockpit (live agent status) ---- */
        .cockpit-bar { display:flex; align-items:center; justify-content:flex-end;
                       gap:.75rem; margin-bottom:1rem; min-height:1.2rem; }
        .cockpit-bar .sub { font-size:.8rem; color:#94a3b8; }
        /* Bulk "close stale" chip — visible only when stale cards exist. */
        .cockpit-bar .close-stale { cursor:pointer; user-select:none; -webkit-user-select:none;
                                    font-size:.7rem; font-weight:600; letter-spacing:.02em;
                                    color:#8b98a5; background:rgba(255,255,255,.06);
                                    border:1px solid rgba(148,163,184,.35);
                                    padding:.16rem .6rem; border-radius:999px;
                                    transition:color .12s, border-color .12s, background .12s; }
        .cockpit-bar .close-stale:hover { color:#ff8aa2; border-color:rgba(255,92,122,.55);
                                          background:rgba(255,92,122,.10); }
        .machines { display:flex; flex-direction:column; gap:1.1rem; }
        /* ===== Cockpit instrument panel =====================================
           One designed header that fuses account-usage *fuel gauges* (left,
           showing quota REMAINING and draining downward) with the machine /
           SSH cluster (right). Two mount points live inside a single static
           shell: #gauges is repainted only by the 60s usageTick; the machine
           cluster #mcluster is repainted only on roster changes by the 1.5s
           cockpitTick. Neither writes the other's node, so the two update
           cadences never fight. If usage is unavailable, #gauges collapses
           (display:none) and the panel shows machines alone — no empty hole. */
        .cockpit-panel { display:flex; align-items:stretch; gap:1.25rem;
                         flex-wrap:wrap; margin-bottom:1.15rem;
                         padding:.8rem 1.15rem; border-radius:14px;
                         background:linear-gradient(180deg,rgba(24,30,48,.72),rgba(12,15,25,.78));
                         border:1px solid rgba(94,240,255,.16);
                         box-shadow:0 1px 0 rgba(255,255,255,.03) inset,
                                    0 0 22px -14px rgba(94,240,255,.6); }
        /* --- fuel-gauge bank (usage) --- */
        .gauge-bank { display:flex; align-items:flex-end; gap:.95rem;
                      padding-right:1.25rem;
                      border-right:1px solid rgba(148,163,184,.2); }
        .gauge { display:flex; flex-direction:column; align-items:center;
                 gap:.32rem; min-width:3.1rem; }
        .gauge .g-pct { font-size:.88rem; font-weight:800; line-height:1;
                        font-variant-numeric:tabular-nums; letter-spacing:.01em; }
        .gauge .g-track { position:relative; width:18px; height:64px;
                          border-radius:6px; overflow:hidden;
                          background:rgba(148,163,184,.12);
                          box-shadow:inset 0 0 0 1px rgba(148,163,184,.18),
                                     inset 0 2px 8px rgba(0,0,0,.55);
                          background-image:repeating-linear-gradient(0deg,
                            transparent 0, transparent 14.5px,
                            rgba(148,163,184,.16) 14.5px, rgba(148,163,184,.16) 15.5px); }
        .gauge .g-fill { position:absolute; left:0; right:0; bottom:0;
                         border-radius:0 0 6px 6px;
                         transition:height .55s cubic-bezier(.4,0,.2,1), background .3s; }
        .gauge .g-fill::before { content:''; position:absolute; left:0; right:0; top:0;
                         height:2px; background:rgba(255,255,255,.6);
                         box-shadow:0 0 7px 1px rgba(255,255,255,.4); }
        .gauge .g-lab { font-size:.62rem; font-weight:800; letter-spacing:.1em;
                        text-transform:uppercase; color:#8aa0b6; line-height:1;
                        white-space:nowrap; }
        .gauge .g-reset { font-size:.58rem; font-weight:600; color:#5a6b80;
                          letter-spacing:.02em; line-height:1; min-height:.72em;
                          white-space:nowrap; }
        /* Color by REMAINING fuel, five bands:
           100-80 neon blue · 80-40 green · 40-25 yellow · 25-10 orange · 10-0 red
           (a value on a boundary takes the higher/better band). */
        .gauge.g-full .g-pct { color:#7fe4ff; }
        .gauge.g-full .g-fill { background:linear-gradient(180deg,#8becff,#1aa5e6);
                                box-shadow:0 0 15px 1px rgba(77,216,255,.9); }
        .gauge.g-ok   .g-pct { color:#7df5a5; }
        .gauge.g-ok   .g-fill { background:linear-gradient(180deg,#6dffa4,#16a34a);
                                box-shadow:0 0 14px 0 rgba(109,255,164,.85); }
        .gauge.g-warn .g-pct { color:#ffe45e; }
        .gauge.g-warn .g-fill { background:linear-gradient(180deg,#ffe86b,#e0c11e);
                                box-shadow:0 0 14px 0 rgba(255,228,94,.85); }
        .gauge.g-deep .g-pct { color:#ff9d57; }
        .gauge.g-deep .g-fill { background:linear-gradient(180deg,#ff9d57,#c25e12);
                                box-shadow:0 0 14px 0 rgba(255,157,87,.85); }
        .gauge.g-crit .g-pct { color:#ff8aa2; }
        .gauge.g-crit .g-fill { background:linear-gradient(180deg,#ff9fb2,#d43a54);
                                box-shadow:0 0 15px 1px rgba(255,138,162,.9); }
        /* faint divider before the per-model gauges */
        .gauge.g-model-first { margin-left:.35rem; padding-left:.85rem;
                               border-left:1px solid rgba(148,163,184,.16); }
        /* --- machine / ssh cluster --- */
        .mcluster { display:flex; flex-wrap:wrap; align-content:center;
                    align-items:center; gap:.55rem .7rem; flex:1 1 auto;
                    min-height:1.4rem; }
        /* Each machine is one chip: health LED + hued name + (remote) a mini
           ssh toggle switch. The chip background binds the three into a single
           designed unit instead of loose text + a boxy pill. */
        .mcluster .ms { display:inline-flex; align-items:center; gap:.55rem;
                        font-size:.78rem; font-weight:600; text-transform:uppercase;
                        letter-spacing:.06em; color:#94a3b8;
                        padding:.34rem .8rem; border-radius:999px;
                        background:rgba(255,255,255,.035);
                        border:1px solid rgba(148,163,184,.15); }
        .mcluster .ms.ms-paused { opacity:.6; }
        .mcluster .msdot { width:.55rem; height:.55rem; border-radius:50%; flex:none;
                           box-shadow:0 0 6px -1px rgba(0,0,0,.6); }
        /* Tunnel on/off: a miniature toggle switch inside the chip. The knob
           position + green glow read live-vs-off at a glance; the health LED
           at the chip's left keeps live / paused / unreachable distinct
           (enabled-but-unreachable = red LED with a green switch). */
        .cockpit-panel .tglbtn { cursor:pointer; user-select:none; -webkit-user-select:none;
                          appearance:none; -webkit-appearance:none; background:none;
                          border:0; margin:0; display:inline-flex; align-items:center;
                          gap:.35rem; padding:.1rem 0 .1rem .15rem; font:inherit; }
        .cockpit-panel .tglbtn .tgl-ssh { font-size:.56rem; font-weight:800;
                          letter-spacing:.12em; text-transform:uppercase; line-height:1; }
        .cockpit-panel .tglbtn .tgl-track { position:relative; width:26px; height:14px;
                          border-radius:999px; flex:none;
                          transition:background .15s, border-color .15s, box-shadow .15s; }
        .cockpit-panel .tglbtn .tgl-knob { position:absolute; top:50%; width:10px;
                          height:10px; border-radius:50%; transform:translateY(-50%);
                          transition:left .18s cubic-bezier(.4,0,.2,1), background .15s; }
        .cockpit-panel .tglbtn.live .tgl-ssh { color:#8fd4a5; }
        .cockpit-panel .tglbtn.live .tgl-track { background:rgba(111,200,140,.22);
                          border:1px solid rgba(111,200,140,.6);
                          box-shadow:0 0 9px -2px rgba(111,220,150,.8),
                                     inset 0 0 5px rgba(111,220,150,.25); }
        .cockpit-panel .tglbtn.live .tgl-knob { left:13px; background:#8fe6a8;
                          box-shadow:0 0 6px 0 rgba(143,230,168,.9); }
        .cockpit-panel .tglbtn.live:hover .tgl-track { background:rgba(111,200,140,.34);
                          border-color:rgba(150,230,175,.9); }
        .cockpit-panel .tglbtn.off .tgl-ssh { color:#6c7a89; }
        .cockpit-panel .tglbtn.off .tgl-track { background:rgba(148,163,184,.1);
                          border:1px solid rgba(148,163,184,.35); }
        .cockpit-panel .tglbtn.off .tgl-knob { left:2px; background:#7a8798; }
        .cockpit-panel .tglbtn.off:hover .tgl-track { background:rgba(148,163,184,.22);
                          border-color:rgba(148,163,184,.65); }
        .cockpit-panel .tglbtn.off:hover .tgl-knob { background:#aeb9c6; }
        /* Left-aligned, wrapping grid: bounded track max keeps cards sane on
           huge windows; sections with few cards stay flush left under their
           header instead of floating in the middle. */
        .grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(345px,440px));
                gap:.85rem; justify-content:start; }
        /* Desaturated full outline conveys state; no bright dots. Elevated
           surface so cards float above the cockpit background. */
        .scard { background:linear-gradient(180deg, rgba(40,34,62,.86), rgba(19,15,32,.9));
                 border:1.5px solid rgba(185,165,255,0.16);
                 border-radius:12px; padding:.85rem 1rem .9rem; position:relative; overflow:hidden;
                 min-height:325px; display:flex; flex-direction:column;
                 box-shadow:0 10px 34px -12px rgba(0,0,0,.85), 0 0 0 1px rgba(0,0,0,.35),
                            0 0 26px -16px rgba(180,80,255,.55);
                 backdrop-filter:blur(4px);
                 cursor:grab; transition:border-color .15s, box-shadow .15s, opacity .15s; }
        .scard:active { cursor:grabbing; }
        /* Focusable (mac-local) cards read as clickable; remote cards keep the
           plain grab/drag affordance. */
        .scard.focusable { cursor:pointer; }
        .scard.focusable:active { cursor:grabbing; }
        .scard.dragging { opacity:.4; }
        .scard.dragover { box-shadow:0 0 0 2px rgba(148,163,184,.5); }
        .scard .st { display:flex; align-items:center; gap:.5rem; margin-bottom:.45rem; }
        .scard .sdot { width:.55rem; height:.55rem; border-radius:50%; flex:none; }
        .scard .state { font-size:.7rem; font-weight:700; text-transform:uppercase; letter-spacing:.05em; }
        .scard .subs { font-size:.64rem; color:#cbd5e1; background:rgba(255,255,255,0.08);
                       padding:.05rem .4rem; border-radius:999px; }
        .scard .ctx { font-size:.64rem; color:#8b98a5; background:rgba(255,255,255,0.05);
                      padding:.05rem .4rem; border-radius:999px; font-family:ui-monospace,Menlo,monospace; }
        /* High-context nudge: amber past CTX_WARN tokens ("time to /compact"),
           red past CTX_CRIT (context limit territory). */
        .scard .ctx.ctx-warn { color:#fbbf24; background:rgba(251,191,36,.10);
                               box-shadow:0 0 0 1px rgba(251,191,36,.35) inset; }
        .scard .ctx.ctx-crit { color:#f87171; background:rgba(248,113,113,.12);
                               box-shadow:0 0 0 1px rgba(248,113,113,.45) inset; }
        /* Permission-mode badge — only shown for non-default modes. */
        .scard .pmode { font-size:.62rem; font-weight:700; letter-spacing:.03em;
                        padding:.05rem .4rem; border-radius:999px; flex:none; }
        .scard .pm-plan   { color:#7fd4e0; background:rgba(0,225,255,.10);
                            box-shadow:0 0 0 1px rgba(0,225,255,.25) inset; }
        .scard .pm-auto   { color:#b8a6e8; background:rgba(139,92,246,.14);
                            box-shadow:0 0 0 1px rgba(139,92,246,.30) inset; }
        .scard .pm-bypass { color:#ffb35c; background:rgba(255,90,60,.16);
                            box-shadow:0 0 0 1px rgba(255,120,60,.45) inset; }
        .scard .age { margin-left:auto; font-size:.68rem; color:#64748b; }
        /* The whole name row is the color band — the window color tints the
           header full-bleed, so each card wears its Ghostty identity. */
        /* No text selection in the header: dbl-click means "edit", and the
           inner controls shouldn't fight the I-beam cursor. */
        /* Header band: a FLAT SOLID fill of the session's assigned color
           (set inline via headStyle). White title text with a soft shadow so
           it stays legible on any hue. */
        .scard .proj { font-size:1.02rem; font-weight:650;
                       display:flex; align-items:center; gap:.42rem;
                       margin:-.85rem -1rem .5rem; padding:.5rem 1rem .45rem;
                       border-bottom:1px solid rgba(0,0,0,0.4);
                       color:#fff; text-shadow:0 1px 2px rgba(0,0,0,0.6);
                       user-select:none; -webkit-user-select:none; }
        .scard.editing .proj { user-select:text; -webkit-user-select:text; }
        .scard .swatch { position:relative; width:.95rem; height:.95rem; border-radius:3px;
                         flex:none; box-shadow:0 0 0 1px rgba(255,255,255,0.35) inset;
                         cursor:pointer; overflow:hidden;
                         background-image:linear-gradient(135deg,#888,#bbb); }
        .scard .swatch input { position:absolute; inset:-4px; opacity:0; cursor:pointer;
                               border:none; padding:0; background:none; }
        .scard .editonly { display:none; }
        .scard.editing .editonly { display:inline-block; }
        /* Dismiss button — soft-removes the card (respawns on next activity).
           Always visible with a dim translucent-white resting state (it sits on
           the solid colored header band); brightens + reddens on hover. */
        .scard .xbtn { background:rgba(0,0,0,0.18); border:none; color:rgba(255,255,255,0.62);
                       cursor:pointer; user-select:none; -webkit-user-select:none;
                       font-size:.92rem; line-height:1; padding:.15rem .34rem; border-radius:5px;
                       opacity:1; transition:color .12s, background .12s; }
        .scard .xbtn:hover { color:#fff; background:rgba(224,90,110,0.55); }
        .scard.editing .xbtn { display:none; }  /* keep it out of edit mode */
        .scard .pname { outline:none; border-radius:5px; padding:.05rem .25rem;
                        margin:-.05rem -.15rem; cursor:default; }
        .scard.editing .pname { cursor:text; background:rgba(255,255,255,0.09);
                                box-shadow:0 0 0 1px rgba(148,163,184,.4); }
        /* Session hash — right-aligned in the header band, WHITE like the
           title (same color + shadow), kept a touch smaller and monospace.
           margin-left:auto floats it right (the pill no longer lives here). */
        .scard .idtag { font-size:.7rem; color:#fff; text-shadow:0 1px 2px rgba(0,0,0,0.6);
                        font-family:ui-monospace,Menlo,monospace; margin-left:auto; }
        /* Which machine this session lives on — readable chip at the card's
           bottom-right, sharing the footer row with the cwd. Mac stays
           dim/neutral; each remote wears its own stable hue (inline hsl from
           machineHue), matching its strip entry. */
        .scard .mtag { font-size:.74rem; font-weight:600;
                       font-family:ui-monospace,Menlo,monospace;
                       padding:.08rem .52rem; border-radius:999px; flex:none;
                       margin-left:auto; }
        .scard .mtag-local { color:#6b7684; background:rgba(255,255,255,.05);
                             box-shadow:0 0 0 1px rgba(255,255,255,.08) inset; }
        /* Sublabel: plain text in normal mode (empty → hidden, no focus), an
           editable field only inside edit mode. */
        .scard .title { font-size:.8rem; color:#e2e8f0; opacity:.9; margin-bottom:.3rem;
                        border-radius:5px; padding:.1rem .25rem; margin-left:-.25rem;
                        outline:none; cursor:default; }
        .scard .title:empty { display:none; }
        /* Explicit :empty variant so the hide rule can never out-cascade this;
           an unmistakable dashed field so the note is obviously writable. */
        .scard.editing .title, .scard.editing .title:empty {
            display:block; cursor:text; min-height:1.6em;
            background:rgba(255,255,255,0.07);
            box-shadow:0 0 0 1px rgba(148,163,184,.45);
            border:1px dashed rgba(148,163,184,.35); }
        .scard.editing .title:empty::before { content:'add note…'; color:#8b98a5; font-style:italic; }
        .scard.editing .title:hover { background:rgba(255,255,255,0.10); }
        .scard.editing .title:focus { background:rgba(255,255,255,0.10); border-style:solid;
                              box-shadow:0 0 0 1px rgba(148,163,184,.6); }
        .scard .lastprompt { font-size:.72rem; color:#93a3b5; line-height:1.4; margin-bottom:.4rem;
                             padding-left:.5rem; border-left:2px solid rgba(148,163,184,.28);
                             display:-webkit-box; -webkit-line-clamp:4; -webkit-box-orient:vertical;
                             overflow:hidden; }
        .scard .lastprompt::before { content:'you: '; color:#5b6773; }
        .scard .activity { font-size:.75rem; color:#9aa7b4; line-height:1.42; margin-bottom:.4rem;
                           display:-webkit-box; -webkit-line-clamp:10; -webkit-box-orient:vertical;
                           overflow:hidden; flex:1; }
        .scard .foot { margin-top:auto; }
        .scard .detail { font-size:.7rem; color:#64748b; overflow:hidden;
                         text-overflow:ellipsis; white-space:nowrap; }
        /* Footer row: cwd on the left (truncates first), machine pill floated
           right. min-width:0 lets the cwd ellipsize instead of pushing the
           pill out of the card. */
        .scard .footrow { display:flex; align-items:center; gap:.5rem; margin-top:.3rem; }
        .scard .cwd { flex:1; min-width:0; font-size:.64rem; color:#55606c;
                      font-family:ui-monospace,Menlo,monospace;
                      overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
        /* State palette (border + label + dot) — saturated enough that
           red / green / blue / gray read instantly apart on the dark theme:
           neon-leaning but still inside the synthwave look. */
        .scard.s-need    { border-color:rgba(255,92,122,.95); }
        .scard.s-need    .state { color:#ff8aa2; }
        .scard.s-need    .sdot { background:#ff5c7a; }
        .scard.s-working { border-color:rgba(62,222,138,.95); }
        .scard.s-working .state { color:#5df0a6; }
        .scard.s-working .sdot { background:#3ede8a; }
        .scard.s-done    { border-color:rgba(84,148,255,.95); }
        .scard.s-done    .state { color:#84b2ff; }
        .scard.s-done    .sdot { background:#5494ff; }
        .scard.s-starting{ border-color:rgba(176,122,255,.95); }
        .scard.s-starting .state { color:#c4a0ff; }
        .scard.s-starting .sdot { background:#b07aff; }
        .scard.s-stale   { border-color:rgba(96,106,120,.7); opacity:.55; }
        .scard.s-stale   .state { color:#7a8492; }
        .scard.s-stale   .sdot { background:#5a6472; }
        /* Attention pulse for "needs you" only. */
        .scard.s-need { animation:sglow 2.4s ease-in-out infinite; }
        @keyframes sglow { 0%,100%{box-shadow:0 0 0 0 rgba(255,92,122,0);}
            50%{box-shadow:0 0 0 3px rgba(255,92,122,.28);} }
        .work-pip { width:.55rem; height:.55rem; border-radius:50%; background:#3ede8a;
                    flex:none; animation:sblink 1.4s ease-in-out infinite; }
        @keyframes sblink { 0%,100%{opacity:1;} 50%{opacity:.3;} }
        .machines .empty { color:#64748b; font-size:.85rem; padding:.3rem 0; }
        .machines .none { color:#64748b; text-align:center; padding:4rem 1rem; }
    </style>
</head>
<body>
    <div class="container">
        <header>
            <nav class="tabs">
                <button class="tab active" id="tab-cockpit" onclick="switchView('cockpit')">🛩️ Cockpit</button>
                <button class="tab" id="tab-launcher" onclick="switchView('launcher')">Launcher</button>
                <button class="tab" id="tab-status" onclick="switchView('status')">History</button>
            </nav>
        </header>

        <div id="view-cockpit">
            <div class="cockpit-bar">
                <button class="close-stale" id="close-stale" style="display:none"
                        title="dismiss every stale card (any live session respawns on its next activity)">✕ close stale</button>
                <span class="sub" id="cockpit-sub"></span>
            </div>
            <div class="cockpit-panel" id="cockpit-panel">
                <div class="gauge-bank" id="gauges" style="display:none"></div>
                <div class="gauge-bank" id="codex-gauges" style="display:none"></div>
                <div class="mcluster" id="mcluster"></div>
            </div>
            <div class="machines" id="machines"><div class="none">Connecting…</div></div>
        </div>

        <div id="view-launcher" style="display:none">
            <div class="vpn-toast" id="vpn-toast"></div>
            <div id="cards" class="lcols"></div>
        </div>

        <div id="view-status" style="display:none">
            <div class="sb-bar">
                <button class="btn btn-secondary sb-back" id="sb-back" style="display:none" onclick="showOverview()">← All projects</button>
                <span class="sb-title" id="sb-title">Storybook</span>
                <span style="flex:1"></span>
                <span class="status-updated" id="sb-updated"></span>
                <button class="btn btn-secondary status-refresh" id="sb-refresh" onclick="loadStorybook(true)">↻ Refresh</button>
            </div>
            <div id="sb-overview" class="sb-overview"></div>
            <div id="sb-timeline" class="sb-timeline" style="display:none"></div>
        </div>
    </div>

    <div class="modal-overlay" id="modal">
        <div class="modal">
            <h2 id="modal-title">Add Project</h2>
            <form id="project-form">
                <input type="hidden" id="edit-index" value="-1">

                <div class="form-group">
                    <label>Name</label>
                    <input type="text" id="project-name" placeholder="My Project" required>
                </div>

                <div class="form-group">
                    <label>Icon (emoji)</label>
                    <input type="text" id="project-icon" placeholder="📁" maxlength="4">
                </div>

                <div class="form-row">
                    <div class="form-group">
                        <label>Area</label>
                        <select id="project-area">
                            <option value="hooktheory">Hooktheory</option>
                            <option value="euvt">EUVT</option>
                            <option value="cxro">CXRO</option>
                            <option value="personal">Personal</option>
                            <option value="system">System</option>
                        </select>
                    </div>
                    <div class="form-group">
                        <label>Home</label>
                        <select id="project-home" onchange="updateHostFields()">
                            <option value="local">💻 Local</option>
                            <option value="mini">🔮 Minerva</option>
                        </select>
                    </div>
                </div>
                <div class="form-group" id="both-group">
                    <label style="display:flex;gap:.5rem;align-items:center;font-weight:normal;">
                        <input type="checkbox" id="project-both" style="width:auto;" onchange="updateHostFields()">
                        <span id="project-both-label">Also on Minerva</span>
                    </label>
                    <small style="color:#7c89a3;font-size:0.72rem;">Lets it run on both machines: a card in both columns (once the folder exists there), ⇄ sync and Move. Nothing is copied until you sync or move.</small>
                </div>

                <div class="form-group">
                    <label>Needs VPN (runs on Minerva)</label>
                    <div style="display:flex;gap:1.2rem">
                        <label style="display:flex;gap:.45rem;align-items:center;font-weight:normal;">
                            <input type="checkbox" class="needs-vpn" value="cxro" style="width:auto;"> CXRO (rose.lbl.gov)
                        </label>
                        <label style="display:flex;gap:.45rem;align-items:center;font-weight:normal;">
                            <input type="checkbox" class="needs-vpn" value="euvtech" style="width:auto;"> euvtech
                        </label>
                    </div>
                    <small style="color:#7c89a3;font-size:0.72rem;">Shows a 🔐 chip on the card and a reminder when launching while the VPN is down.</small>
                </div>

                <div class="form-group" id="move-group" style="display:none">
                    <button type="button" class="btn btn-secondary" id="move-btn" onclick="toggleMovePanel()">Move…</button>
                    <div id="move-panel" style="display:none; margin-top:0.75rem">
                        <small style="color:#7c89a3;font-size:0.72rem;display:block;margin-bottom:0.6rem" id="move-desc"></small>
                        <div style="display:flex;gap:0.5rem">
                            <button type="button" class="btn btn-secondary" id="move-dry" onclick="runMove(true)">Check (dry run)</button>
                            <button type="button" class="btn btn-primary" id="move-go" onclick="runMove(false)">Move</button>
                        </div>
                        <div class="move-log" id="move-log"></div>
                    </div>
                </div>

                <div class="form-group">
                    <label>Directory Path</label>
                    <input type="text" id="project-directory" placeholder="/path/to/project">
                    <small style="color:#7c89a3;font-size:0.72rem;">Local path — or, if SSH is set, the remote working dir to cd into on connect.</small>
                </div>

                <div class="form-group">
                    <label>SSH Command (optional, other hosts)</label>
                    <input type="text" id="project-ssh" placeholder="user@hostname" oninput="updateHostFields()">
                    <small style="color:#7c89a3;font-size:0.72rem;">For hosts other than Minerva (use Home for that). If set, connects via ssh -t and cd's into Directory Path above; Home is then ignored.</small>
                </div>

                <div class="form-group" id="remote-opts">
                    <label style="display:flex;gap:.5rem;align-items:center;font-weight:normal;">
                        <input type="checkbox" id="project-tmux" style="width:auto;"> Persistent tmux session
                    </label>
                    <label style="display:flex;gap:.5rem;align-items:center;font-weight:normal;">
                        <input type="checkbox" id="project-mosh" style="width:auto;"> Connect with mosh instead of ssh
                    </label>
                    <small style="color:#7c89a3;font-size:0.72rem;">For Minerva (and SSH-host) windows only; local windows are plain Ghostty. tmux: reattaches to a session named after the project, so closing the window only detaches. mosh: the window survives sleep / network changes.</small>
                </div>

                <details class="adv">
                    <summary>Advanced (Minerva session, move/sync setup)</summary>
                    <div class="form-group">
                        <label>tmux session name on Minerva</label>
                        <input type="text" id="project-tmux-session" placeholder="(derived from the name)">
                    </div>
                    <div class="form-group">
                        <label>Setup command after a move</label>
                        <input type="text" id="project-setup" placeholder="e.g. npm ci">
                    </div>
                    <div class="form-group">
                        <label>Extra gitignored files to copy on move / sync</label>
                        <input type="text" id="project-sync-extra" placeholder="e.g. .env, config/local.json">
                    </div>
                    <div class="form-group">
                        <label>Ports to forward from Minerva to localhost</label>
                        <input type="text" id="project-forward-ports" placeholder="e.g. 5173-5178, 3000" title="While the project's tmux session runs on Minerva, these ports are forwarded to this laptop's localhost over ssh.">
                    </div>
                </details>

                <div class="form-group">
                    <label>Background Color</label>
                    <div class="color-input-wrapper">
                        <input type="color" id="project-bg-picker" value="#1a1a2e">
                        <input type="text" id="project-bg" placeholder="#1a1a2e" required>
                    </div>
                </div>

                <div class="form-group">
                    <label>Foreground Color</label>
                    <div class="color-input-wrapper">
                        <input type="color" id="project-fg-picker" value="#ffffff">
                        <input type="text" id="project-fg" placeholder="#ffffff" required>
                    </div>
                </div>

                <div class="modal-actions">
                    <button type="button" class="btn btn-danger" id="delete-btn" style="display:none">Delete</button>
                    <button type="button" class="btn btn-secondary" onclick="closeModal()">Cancel</button>
                    <button type="submit" class="btn btn-primary">Save</button>
                </div>
            </form>
        </div>
    </div>

    <div class="modal-overlay" id="sync-modal" onclick="if (event.target === this) closeSyncModal()">
        <div class="modal sync-modal">
            <h2 id="sync-title">⇄ Sync</h2>
            <div class="sync-sub" id="sync-sub"></div>
            <div class="seg sync-dir" id="sync-dir">
                <button type="button" data-d="to_mini" onclick="setSyncDir('to_mini')">💻 Local → 🔮 Minerva</button>
                <button type="button" data-d="to_local" onclick="setSyncDir('to_local')">🔮 Minerva → 💻 Local</button>
            </div>
            <label class="sync-opt" id="sync-unc-wrap">
                <input type="checkbox" id="sync-unc" style="width:auto;" onchange="syncParamsChanged()"> Include uncommitted changes
            </label>
            <div class="sync-note" id="sync-note"></div>
            <div class="sync-btns">
                <button type="button" class="btn btn-secondary" id="sync-check" onclick="runSync(true)">Check</button>
                <button type="button" class="btn btn-primary" id="sync-go" onclick="runSync(false)" disabled>Sync</button>
                <span class="spacer"></span>
                <button type="button" class="btn-link" onclick="openMoveFromSync()" title="make the other machine this project's home">Move…</button>
                <button type="button" class="btn btn-secondary" onclick="closeSyncModal()">Close</button>
            </div>
            <div class="move-log" id="sync-log"></div>
        </div>
    </div>

    <script>
        let projects = [];

        async function loadProjects() {
            try {
                const res = await fetch('/api/projects');
                projects = await res.json();
                console.log('Loaded projects:', projects);
            } catch (err) {
                console.error('Failed to load projects:', err);
                projects = [];
            }
            renderCards();
        }

        // ---- Launcher: areas, homes (laptop / mini), live mini sessions ----
        const AREAS = [['hooktheory','Hooktheory'], ['euvt','EUVT'], ['cxro','CXRO'],
                       ['personal','Personal'], ['system','System']];
        const HOST_NAME = { local: 'Local', mini: 'Minerva' };
        const HOST_ICON = { local: '💻', mini: '🔮' };
        function locBadgeHtml(home) {
            return home === 'mini'
                ? `<span class="loc-badge minerva" title="lives on Minerva (the Mac mini)"><span class="em">🔮</span>MINERVA</span>`
                : `<span class="loc-badge laptop" title="lives on this computer"><span class="em">💻</span>LOCAL</span>`;
        }
        let miniInfo = null;
        let lastPresenceKey = '';
        const VPN_KEYS = ['cxro', 'euvtech'];
        const VPN_LABEL = { cxro: 'CXRO', euvtech: 'euvtech' };
        // forward_ports: [5173, "5174-5176"] or "5173-5178, 3000" -> sorted ints
        function parsePorts(spec) {
            const items = Array.isArray(spec) ? spec : (spec == null ? [] : [spec]);
            const out = new Set();
            items.forEach(it => String(it).split(/[\s,]+/).filter(Boolean).forEach(part => {
                const [a, b] = part.split('-');
                const lo = parseInt(a, 10), hi = parseInt(b || a, 10);
                if (lo >= 1 && hi <= 65535 && lo <= hi && hi - lo < 32)
                    for (let x = lo; x <= hi; x++) out.add(x);
            }));
            return [...out].sort((x, y) => x - y).slice(0, 32);
        }
        function portsText(ports) {   // [5173..5178, 3000] -> "3000, 5173-5178"
            const runs = [];
            (ports || []).forEach(x => {
                const r = runs[runs.length - 1];
                if (r && x === r[1] + 1) r[1] = x; else runs.push([x, x]);
            });
            return runs.map(([a, b]) => a === b ? `${a}` : `${a}-${b}`).join(', ');
        }
        function needsVpnOf(p) { return (Array.isArray(p.needs_vpn) ? p.needs_vpn : []).filter(v => VPN_KEYS.includes(v)); }
        function vpnState(v) { return (((miniInfo || {}).vpns || {})[v] || {}).state || 'unknown'; }

        function isGenericRemote(p) { const s = (p.ssh || '').trim(); return !!s && s !== 'rm-mini'; }
        function homeOf(p) {
            if (isGenericRemote(p)) return 'remote';
            if (p.home === 'local' || p.home === 'mini') return p.home;
            return (p.ssh || '').trim() === 'rm-mini' ? 'mini' : 'local';
        }
        function hostsOf(p) {
            if (isGenericRemote(p)) return [];
            const h = (p.hosts || []).filter(x => x === 'local' || x === 'mini');
            return h.length ? h : ['local', 'mini'];
        }
        function otherHostOf(p) {
            const hosts = hostsOf(p);
            if (hosts.length < 2) return null;
            return homeOf(p) === 'mini' ? 'local' : 'mini';
        }
        function areaOf(p) { return AREAS.some(a => a[0] === p.area) ? p.area : 'personal'; }
        // Launcher column a project lives in: Minerva for mini-home projects,
        // Local for everything else (incl. generic ssh remotes).
        function colOf(p) { return homeOf(p) === 'mini' ? 'mini' : 'local'; }
        // Columns a project gets a card in: its home, plus the other machine
        // when its hosts allow it and the directory exists there. A card
        // launches on its own column's machine.
        function colsOf(p) {
            const home = colOf(p), other = otherHostOf(p);
            if (!other) return [home];
            const key = other === 'mini' ? 'present_mini' : 'present_local';
            const pres = miniInfo && miniInfo[key];
            const there = Array.isArray(pres) && pres.includes(p.name);
            return there ? ['local', 'mini'] : [home];
        }
        function presenceKey() {
            return (projects || []).map(p => p.name + ':' + colsOf(p).join('+')).join('|');
        }

        function projectCardHtml(p, i, col) {
            const home = homeOf(p);
            const other = otherHostOf(p);
            const isHome = col === colOf(p);
            const both = colsOf(p).length > 1;
            const live = col === 'mini'
                ? `<span class="card-live unknown" data-live="${escapeHtml(p.name)}" title="checking Minerva…"></span>` : '';
            const warn = other ? `<span class="card-warn" data-warn="${escapeHtml(p.name)}" style="display:none" onclick="event.stopPropagation(); openSyncFromWarn(${i})">⚠️</span>` : '';
            const vpn = needsVpnOf(p).length
                ? `<span class="card-vpn" data-vpn="${escapeHtml(p.name)}" title="needs VPN: ${needsVpnOf(p).map(v => VPN_LABEL[v]).join(', ')}">🔐</span>` : '';
            const fwdPorts = parsePorts(p.forward_ports);
            const fwd = col === 'mini' && fwdPorts.length
                ? `<span class="card-fwd" data-fwd="${escapeHtml(p.name)}" title="forwards ${portsText(fwdPorts)} while its tmux session runs">⇆</span>` : '';
            // Corner mark: "ssh" for generic remotes; a small "home" tag on the
            // home copy of a project that has cards in both columns.
            const mark = home === 'remote'
                ? `<span class="card-mark" title="ssh ${escapeHtml(p.ssh)}">ssh</span>`
                : (both && isHome) ? `<span class="card-mark home" title="home: ${HOST_NAME[home]} (where it normally runs; Move changes it)">home</span>` : '';
            // Buttons inside the draggable card: suspend the card's drag while
            // pressed so a click never turns into a reorder.
            const noDrag = `draggable="false" onpointerdown="this.closest('.card').draggable=false" onpointerup="this.closest('.card').draggable=true" onpointerleave="this.closest('.card').draggable=true"`;
            const hover = `<div class="card-hover">` +
                (other && !both ? `<button ${noDrag} onclick="event.stopPropagation(); launch(${i}, '${other}', event)" title="focus or open its ${HOST_NAME[other]} window (⌥-click: always a new window)">${HOST_ICON[other]} ${HOST_NAME[other]}</button>` : '') +
                (other ? `<button ${noDrag} onclick="event.stopPropagation(); openSyncModal(${i})" title="sync the Local and Minerva copies (home stays ${HOST_NAME[home]})">⇄</button>` : '') +
                `<button ${noDrag} onclick="event.stopPropagation(); openEditModal(${i})" title="edit">✎</button>` +
                `<button ${noDrag} onclick="event.stopPropagation(); openInfo(${i})" title="project info &amp; history">ℹ</button>` +
                `</div>`;
            const where = home === 'remote' ? 'ssh ' + p.ssh : (HOST_NAME[col] || '');
            const path = home === 'remote' ? `${p.ssh}:${p.directory || '~'}` : (p.directory || '');
            const tip = `${p.name}\n${path}\n\nClick: focus its ${where} window, or open one · ⌥-click: new window · drag to reorder`;
            return `
                <div class="card project-card" draggable="true" data-index="${i}" data-area="${areaOf(p)}" data-host="${col}" data-home="${isHome ? 1 : 0}" title="${escapeHtml(tip)}" style="background: ${escapeHtml(p.background)}; color: ${escapeHtml(p.foreground || '#ffffff')}" onclick="launch(${i}, ${home === 'remote' ? 'null' : `'${col}'`}, event)">
                    <div class="card-status">${live}${warn}${vpn}${fwd}</div>
                    ${mark}
                    <div class="card-icon">${escapeHtml(p.icon || '📁')}</div>
                    <div class="card-name">${escapeHtml(p.name)}</div>
                    ${hover}
                </div>`;
        }

        function launcherColumnHtml(host) {
            const items = (projects || []).map((p, i) => [p, i]).filter(([p]) => colsOf(p).includes(host));
            const rows = AREAS.map(([key, label]) => {
                const inArea = items.filter(([p]) => areaOf(p) === key);
                return `
                    <div class="arow${inArea.length ? '' : ' empty'}" data-area="${key}">
                        <div class="arow-label">${label}<span class="n">${inArea.length || ''}</span></div>
                        <div class="cards" data-area="${key}" data-host="${host}">${inArea.map(([p, i]) => projectCardHtml(p, i, host)).join('')}</div>
                    </div>`;
            }).join('');
            const head = host === 'mini'
                ? `<div class="lcol-head">
                        <span class="lcol-title">🔮 Minerva</span><span class="n">${items.length}</span>
                        <span class="spacer"></span>
                        <button class="lcol-add" onclick="openAddModal('mini')" title="add a project that lives on Minerva">＋ Add</button>
                        <div class="lcol-portal">
                            <span class="mini-status" id="mini-status"></span>
                            <span class="vpn-strip" id="vpn-strip"></span>
                        </div>
                   </div>`
                : `<div class="lcol-head">
                        <span class="lcol-title">💻 Local</span><span class="n">${items.length}</span>
                        <span class="spacer"></span>
                        <button class="lcol-add" onclick="openAddModal('local')" title="add a project">＋ Add</button>
                   </div>`;
            return `<section class="lcol" data-host="${host}">${head}${rows}</section>`;
        }

        function renderCards() {
            const container = document.getElementById('cards');
            if (!container) return;
            container.innerHTML = launcherColumnHtml('mini') + launcherColumnHtml('local');
            wireProjectDrag(container);
            applyMiniInfo();
            alignColumns();
        }

        // Line the two columns up: same header height, and each area row as
        // tall as its counterpart (an area present on only one side gets a
        // blank spacer row on the other). Skipped when the columns stack.
        function alignColumns() {
            const cols = [...document.querySelectorAll('#cards .lcol')];
            const els = [];
            cols.forEach(c => c.querySelectorAll('.lcol-head, .arow').forEach(e => {
                e.style.minHeight = ''; e.classList.remove('pad'); els.push(e);
            }));
            if (cols.length !== 2 || cols[0].offsetTop !== cols[1].offsetTop) return;
            const heads = cols.map(c => c.querySelector('.lcol-head'));
            const hh = Math.max(...heads.map(h => h.offsetHeight));
            heads.forEach(h => h.style.minHeight = hh + 'px');
            AREAS.forEach(([key]) => {
                const rows = cols.map(c => c.querySelector(`.arow[data-area="${key}"]`));
                if (rows.some(x => !x) || rows.every(x => x.classList.contains('empty'))) return;
                rows.forEach(x => { if (x.classList.contains('empty')) x.classList.add('pad'); });
                const h = Math.max(...rows.map(x => x.offsetHeight));
                rows.forEach(x => x.style.minHeight = h + 'px');
            });
        }
        window.addEventListener('resize', () => alignColumns());

        // Drag a project card onto another to move it before/after that card
        // (by which half of the target the pointer is over), or onto an area
        // row's empty space to append it there. Dropping into another area
        // row changes the project's area. Saved to the config immediately.
        // Dropping onto the OTHER column never moves anything by itself: it
        // opens the Move flow (edit modal → Move panel, dry-run check first).
        let dragFrom = null;
        function wireProjectDrag(container) {
            const clearMarks = () => container.querySelectorAll('.drop-before, .drop-after, .drop-zone, .drop-move')
                .forEach(el => el.classList.remove('drop-before', 'drop-after', 'drop-zone', 'drop-move'));
            const finish = async () => { renderCards(); await saveProjects(); };
            let dragColumn = null;
            const dragCol = () => dragFrom === null ? null : dragColumn;
            const endDrag = () => {
                document.body.classList.remove('proj-dragging', 'drag-host-local', 'drag-host-mini');
                clearMarks();
                dragFrom = null;
            };
            container.querySelectorAll('.project-card').forEach(card => {
                card.addEventListener('dragstart', e => {
                    dragFrom = parseInt(card.dataset.index);
                    dragColumn = card.dataset.host;
                    card.classList.add('dragging');
                    document.body.classList.add('proj-dragging', 'drag-host-' + dragColumn);
                    e.dataTransfer.effectAllowed = 'move';
                    e.dataTransfer.setData('text/plain', String(dragFrom));
                });
                card.addEventListener('dragend', () => {
                    card.classList.remove('dragging');
                    endDrag();
                });
                card.addEventListener('dragover', e => {
                    if (dragFrom === null || card.dataset.host !== dragCol()) return;  // other column: bubbles to .lcol
                    e.preventDefault();
                    e.stopPropagation();
                    e.dataTransfer.dropEffect = 'move';
                    const r = card.getBoundingClientRect();
                    const after = (e.clientX - r.left) > r.width / 2;
                    clearMarks();
                    if (parseInt(card.dataset.index) !== dragFrom)
                        card.classList.add(after ? 'drop-after' : 'drop-before');
                });
                card.addEventListener('drop', async e => {
                    if (dragFrom === null || card.dataset.host !== dragCol()) return;
                    e.preventDefault();
                    e.stopPropagation();
                    const to = parseInt(card.dataset.index);
                    const r = card.getBoundingClientRect();
                    const after = (e.clientX - r.left) > r.width / 2;
                    const from = dragFrom;
                    endDrag();
                    if (to === from) return;
                    const area = card.dataset.area;
                    const [moved] = projects.splice(from, 1);
                    let insertAt = to + (after ? 1 : 0);
                    if (from < insertAt) insertAt -= 1;   // indices shifted by the removal
                    projects.splice(insertAt, 0, moved);
                    if (area && areaOf(moved) !== area) moved.area = area;
                    await finish();
                });
            });
            // Dropping on an area row's empty space: append to that area.
            container.querySelectorAll('.cards[data-area]').forEach(grid => {
                grid.addEventListener('dragover', e => {
                    if (dragFrom === null || grid.dataset.host !== dragCol()) return;
                    e.preventDefault();
                    e.stopPropagation();
                    e.dataTransfer.dropEffect = 'move';
                    clearMarks();
                    grid.classList.add('drop-zone');
                });
                grid.addEventListener('dragleave', e => {
                    if (!grid.contains(e.relatedTarget)) grid.classList.remove('drop-zone');
                });
                grid.addEventListener('drop', async e => {
                    if (dragFrom === null || grid.dataset.host !== dragCol()) return;
                    e.preventDefault();
                    e.stopPropagation();
                    const area = grid.dataset.area;
                    const from = dragFrom;
                    endDrag();
                    const [moved] = projects.splice(from, 1);
                    moved.area = area;
                    let last = -1;
                    projects.forEach((p, i) => { if (areaOf(p) === area && colOf(p) === colOf(moved)) last = i; });
                    if (last < 0) projects.forEach((p, i) => { if (areaOf(p) === area) last = i; });
                    projects.splice(last >= 0 ? last + 1 : projects.length, 0, moved);
                    await finish();
                });
            });
            // The OTHER column: highlight, and on drop open the Move flow.
            container.querySelectorAll('.lcol').forEach(col => {
                col.addEventListener('dragover', e => {
                    if (dragFrom === null || col.dataset.host === dragCol()) return;
                    e.preventDefault();
                    e.dataTransfer.dropEffect = 'move';
                    if (!col.classList.contains('drop-move')) {
                        clearMarks();
                        const p = projects[dragFrom];
                        col.dataset.moveHint = colOf(p) === col.dataset.host
                            ? `${p.name} already lives on ${HOST_NAME[col.dataset.host]}`
                            : otherHostOf(p) === col.dataset.host
                            ? `drop to move ${p.name} to ${HOST_NAME[col.dataset.host]}… (opens the Move check)`
                            : `${p.name} can't live on ${HOST_NAME[col.dataset.host]}`;
                        col.classList.add('drop-move');
                    }
                });
                col.addEventListener('dragleave', e => {
                    if (!col.contains(e.relatedTarget)) col.classList.remove('drop-move');
                });
                col.addEventListener('drop', e => {
                    if (dragFrom === null || col.dataset.host === dragCol()) return;
                    e.preventDefault();
                    const from = dragFrom;
                    endDrag();
                    if (colOf(projects[from]) === col.dataset.host) return;
                    openMoveFlow(from, col.dataset.host);
                });
            });
        }

        // Cross-column drop: open the project's edit modal with the Move panel
        // showing (nothing moves until the user runs Check / Move there).
        function openMoveFlow(index, host) {
            const p = projects[index];
            if (!p) return;
            if (otherHostOf(p) !== host) {
                const why = homeOf(p) === 'remote' ? `it's an ssh project (${p.ssh})`
                    : `its hosts are ${hostsOf(p).map(h => HOST_NAME[h]).join(', ')}`;
                showVpnToast(null, `${p.name} can't move to ${HOST_NAME[host]}: ${why}. Edit the project to change that.`);
                return;
            }
            openEditModal(index);
            document.getElementById('move-panel').style.display = '';
            document.getElementById('move-group').scrollIntoView({ block: 'center' });
        }

        // Live mini state: dots on mini-home cards + ⚠️ when the non-home copy
        // of a two-host project has uncommitted changes. Patches the DOM in
        // place (no re-render) so hover/drag aren't disturbed.
        function applyMiniInfo() {
            const d = miniInfo;
            const st = document.getElementById('mini-status');
            if (st) {
                if (!d || d.pending) st.innerHTML = '<span class="reach"></span>checking…';
                else if (!d.reachable) st.innerHTML = '<span class="reach down"></span>unreachable';
                else { const n = Object.keys(d.sessions || {}).length;
                       st.innerHTML = `<span class="reach up"></span>reachable · ${n} tmux session${n === 1 ? '' : 's'}`; }
            }
            document.querySelectorAll('#cards [data-live]').forEach(el => {
                const name = el.dataset.live;
                if (!d || d.pending) { el.className = 'card-live unknown'; el.title = 'checking Minerva…'; return; }
                if (!d.reachable) { el.className = 'card-live unknown'; el.title = 'Minerva unreachable'; return; }
                const s = (d.projects || {})[name];
                if (s && s.live) {
                    el.className = 'card-live on';
                    el.title = `tmux ${s.session} is running · ${s.attached} client(s) attached · ` +
                               (s.claude ? 'claude running' : 'no claude');
                } else {
                    el.className = 'card-live';
                    el.title = `tmux ${s ? s.session : ''} not running on Minerva`;
                }
            });
            renderVpnStrip();
            alignColumns();
            document.querySelectorAll('#cards [data-vpn]').forEach(el => {
                const p = projects.find(x => x.name === el.dataset.vpn);
                const need = p ? needsVpnOf(p) : [];
                const down = need.filter(v => vpnState(v) !== 'up');
                el.className = 'card-vpn ' + (down.length ? 'bad' : 'ok');
                el.title = down.length
                    ? 'needs VPN · not up: ' + down.map(v => `${VPN_LABEL[v]} (${VPN_STATE_TEXT[vpnState(v)] || vpnState(v)})`).join(', ')
                    : 'needs VPN · all up: ' + need.map(v => VPN_LABEL[v]).join(', ');
            });
            document.querySelectorAll('#cards [data-fwd]').forEach(el => {
                const p = projects.find(x => x.name === el.dataset.fwd);
                const want = p ? portsText(parsePorts(p.forward_ports)) : '';
                const f = d && (d.forwards || {})[el.dataset.fwd];
                if (!f) {
                    el.className = 'card-fwd';
                    el.title = `forwards ${want} to localhost while its tmux session runs (not running now)`;
                    return;
                }
                el.className = 'card-fwd ' + (f.state === 'up' && !f.busy.length ? 'ok' : (f.ports.length ? 'partial' : 'bad'));
                el.title = (f.ports.length ? `forwarding to localhost: ${portsText(f.ports)}` : 'not forwarding') +
                    (f.state === 'starting' ? ' (starting…)' : '') +
                    (f.busy.length ? `\nalready in use on this laptop (retried when free): ${portsText(f.busy)}` : '') +
                    (f.error ? `\nlast error: ${f.error}` : '');
            });
            document.querySelectorAll('#cards [data-warn]').forEach(el => {
                const w = d && (d.dirty || {})[el.dataset.warn];
                el.style.display = w ? '' : 'none';
                if (w) {
                    const p = projects.find(x => x.name === el.dataset.warn);
                    const home = p ? homeOf(p) : null;
                    el.title = `The ${HOST_NAME[w.host]} copy has ${w.files} uncommitted change(s)` +
                        (home && home !== w.host ? ` (${HOST_NAME[home]} is home).` : '.') +
                        ` Click to Sync ${HOST_NAME[w.host]} → ${HOST_NAME[w.host === 'mini' ? 'local' : 'mini']} with "Include uncommitted changes", or commit and push them.`;
                }
            });
        }

        async function pollMini() {
            try { miniInfo = await (await fetch('/api/mini/sessions')).json(); }
            catch (e) { miniInfo = { reachable: false }; }
            if (presenceKey() !== lastPresenceKey) { lastPresenceKey = presenceKey(); renderCards(); }
            applyMiniInfo();
        }
        // 15 s normally; ~4 s while euvtech waits for sign-in (or right after
        // a VPN action) so the Sign in button shows up promptly.
        let vpnFastUntil = 0;
        function miniPollDelay() {
            const e = vpnState('euvtech');
            return (miniInfo && miniInfo.fast) || e === 'auth_pending' || e === 'starting'
                   || Date.now() < vpnFastUntil ? 4000 : 15000;
        }
        (function miniPollLoop() {
            setTimeout(async () => {
                const v = document.getElementById('view-launcher');
                if (v && v.style.display !== 'none' && !document.hidden) await pollMini();
                miniPollLoop();
            }, miniPollDelay());
        })();

        // ---- VPNs (both run on the mini) ----
        const VPN_STATE_TEXT = { up: 'up', down: 'down', auth_pending: 'waiting for sign-in',
                                 starting: 'starting…', unknown: 'unknown' };
        function vpnActionsHtml(v, st, primary) {
            const cls = primary ? 'vpn-btn primary' : 'vpn-btn';
            if (v === 'cxro')
                return st === 'down' ? `<button class="${cls}" onclick="vpnAction('cxro','restart', this)" title="opens a window on Minerva for sudo launchctl kickstart">Restart</button>` : '';
            if (st === 'down') return `<button class="${cls}" onclick="vpnAction('euvtech','connect', this)">Connect</button>`;
            if (st === 'auth_pending') {
                const url = ((miniInfo.vpns || {}).euvtech || {}).signin_url;
                return url ? `<button class="vpn-btn primary" onclick="vpnSignIn()">Sign in</button>`
                           : `<button class="${cls}" onclick="vpnAction('euvtech','connect', this)" title="no sign-in URL yet: open the VPN window">Open window</button>`;
            }
            return '';
        }
        function renderVpnStrip() {
            const el = document.getElementById('vpn-strip');
            if (!el) return;
            const d = miniInfo;
            if (!d || d.pending || !d.reachable) { el.innerHTML = ''; return; }
            el.innerHTML = '<span class="vpn-pre" title="these VPNs run on Minerva, not this computer">VPNs:</span>' + VPN_KEYS.map(v => {
                const st = vpnState(v);
                const dot = st === 'up' ? 'up' : st === 'down' ? 'down' : st === 'unknown' ? 'unknown' : 'pending';
                const extra = (v === 'euvtech' && (st === 'up' || st === 'starting' || st === 'auth_pending'))
                    ? `<button class="vpn-btn quiet" onclick="vpnAction('euvtech','disconnect', this)" title="send Ctrl-C to the VPN window">✕</button>` : '';
                return `<span class="vpn-item" title="${VPN_LABEL[v]} VPN on Minerva: ${VPN_STATE_TEXT[st] || st}">` +
                       `<b>${VPN_LABEL[v]}</b><span class="vdot ${dot}"></span>${VPN_STATE_TEXT[st] || st}` +
                       `${vpnActionsHtml(v, st, false)}${extra}</span>`;
            }).join('');
            refreshVpnToast();
        }
        // The newest URL is read at click time: an older one is no longer valid.
        function vpnSignIn() {
            const url = (((miniInfo || {}).vpns || {}).euvtech || {}).signin_url;
            if (url && /^https:\/\//.test(url)) window.open(url, '_blank', 'noopener');
        }
        async function vpnAction(v, action, btn) {
            if (action === 'disconnect' && !confirm('Disconnect euvtech (Ctrl-C in the VPN window)?')) return;
            if (btn) btn.disabled = true;
            try {
                const res = await fetch(`/api/vpn/${v}/${action}`, { method: 'POST' });
                const r = await res.json().catch(() => ({}));
                vpnFastUntil = Date.now() + 120000;
                showVpnToast(null, r.ok ? (r.hint || 'done') : ('⚠️ ' + (r.error || ('failed: ' + res.status))));
                setTimeout(pollMini, 1500);
            } catch (e) {
                showVpnToast(null, '⚠️ request failed: ' + e);
            } finally {
                if (btn) btn.disabled = false;
            }
        }
        // Non-blocking toast. With `need` (a project's needed VPNs) it lists the
        // ones that are down with their actions, and refreshes as they change.
        let vpnToastNeed = null, vpnToastTimer = null;
        function showVpnToast(need, note, title) {
            const el = document.getElementById('vpn-toast');
            if (need) { vpnToastNeed = { need, title: title || '' }; }
            el.dataset.note = note || '';
            clearTimeout(vpnToastTimer);
            vpnToastTimer = setTimeout(hideVpnToast, need ? 60000 : 12000);
            refreshVpnToast(true);
        }
        function hideVpnToast() {
            const el = document.getElementById('vpn-toast');
            el.classList.remove('show'); vpnToastNeed = null; el.dataset.note = '';
        }
        function refreshVpnToast(force) {
            const el = document.getElementById('vpn-toast');
            if (!el || (!force && !el.classList.contains('show'))) return;
            const note = el.dataset.note || '';
            let body = '';
            if (vpnToastNeed) {
                const down = vpnToastNeed.need.filter(v => vpnState(v) !== 'up');
                if (!down.length) {
                    body = `🔐 <b>${escapeHtml(vpnToastNeed.title)}</b>: all needed VPNs are up.`;
                    clearTimeout(vpnToastTimer); vpnToastTimer = setTimeout(hideVpnToast, 4000);
                } else {
                    body = `🔐 <b>${escapeHtml(vpnToastNeed.title)}</b> launched, but it needs a VPN that isn't up:` +
                        down.map(v => `<div class="row"><b>${VPN_LABEL[v]}</b>` +
                            `<span class="vdot ${vpnState(v) === 'down' ? 'down' : vpnState(v) === 'unknown' ? 'unknown' : 'pending'}"></span>` +
                            `${VPN_STATE_TEXT[vpnState(v)] || vpnState(v)} ${vpnActionsHtml(v, vpnState(v), true)}</div>`).join('');
                }
            }
            if (!body && !note) { el.classList.remove('show'); return; }
            el.innerHTML = `<button class="x" onclick="hideVpnToast()" title="dismiss">✕</button>${body}` +
                           (note ? `<div class="note">${escapeHtml(note)}</div>` : '');
            el.classList.add('show');
        }

        function truncatePath(path) {
            if (path.length > 35) return '...' + path.slice(-32);
            return path;
        }

        function escapeHtml(str) {
            return String(str == null ? '' : str)
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;')
                .replace(/'/g, '&#39;');
        }

        // Open the standalone per-project info window (git history + AI briefing
        // + a launch-terminal button). A named target keeps re-opening the same
        // project in the same window rather than piling up tabs.
        function openInfo(index) {
            const p = projects[index];
            if (!p) return;
            window.open('/project?name=' + encodeURIComponent(p.name),
                        'ghostty_info_' + p.name,
                        'width=920,height=1040,menubar=no,toolbar=no,location=no');
        }

        // The server resolves how to launch (laptop dir / mini mosh+tmux /
        // generic ssh) from the saved config; host defaults to the home. An
        // existing window for that project+host is focused instead of opening
        // a duplicate; ⌥-click (Option/Alt) always opens a new window.
        async function launch(index, host, ev) {
            const p = projects[index];
            if (!p) return;
            const force = !!(ev && ev.altKey);
            const res = await fetch('/api/launch', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ name: p.name, host: host || null, force })
            });
            const r = await res.json().catch(() => ({}));
            if (!res.ok || !r.ok) {
                alert('Launch failed: ' + (r.error || r.focus_error || res.status));
            } else {
                const card = document.querySelector(`#cards .project-card[data-index="${index}"][data-host="${host || colOf(p)}"]`);
                if (card) { card.classList.remove('flash'); void card.offsetWidth; card.classList.add('flash'); }
                if (r.focus_error)
                    showVpnToast(null, `${p.name}: its window is open but couldn't be focused ` +
                        `(${r.focus_error}), so a new one was opened.` +
                        (r.hs_unreachable ? ' Is Hammerspoon running?' : ''));
                const need = needsVpnOf(p);
                if (!r.focused && need.some(v => vpnState(v) !== 'up')) showVpnToast(need, '', p.name);
            }
            if (!r.focused && (homeOf(p) === 'mini' || host === 'mini')) setTimeout(pollMini, 4000);
        }

        function openAddModal(home) {
            document.getElementById('modal-title').textContent = 'Add Project';
            document.getElementById('edit-index').value = -1;
            document.getElementById('project-name').value = '';
            document.getElementById('project-icon').value = '📁';
            document.getElementById('project-directory').value = '';
            document.getElementById('project-ssh').value = '';
            document.getElementById('project-tmux').checked = true;
            document.getElementById('project-mosh').checked = true;
            setExtraFields({ area: 'personal', home: home === 'mini' ? 'mini' : 'local',
                             hosts: [home === 'mini' ? 'mini' : 'local'] }, false);
            document.getElementById('project-bg').value = '#1a1a2e';
            document.getElementById('project-bg-picker').value = '#1a1a2e';
            document.getElementById('project-fg').value = '#ffffff';
            document.getElementById('project-fg-picker').value = '#ffffff';
            document.getElementById('delete-btn').style.display = 'none';
            document.getElementById('modal').classList.add('active');
        }

        function openEditModal(index) {
            const p = projects[index];
            document.getElementById('modal-title').textContent = 'Edit Project';
            document.getElementById('edit-index').value = index;
            document.getElementById('project-name').value = p.name;
            document.getElementById('project-icon').value = p.icon || '📁';
            document.getElementById('project-directory').value = p.directory || '';
            document.getElementById('project-ssh').value = p.ssh || '';
            const remoteDefault = !isGenericRemote(p);   // Minerva: on unless turned off
            document.getElementById('project-tmux').checked = remoteDefault ? p.tmux !== false : !!p.tmux;
            document.getElementById('project-mosh').checked = remoteDefault ? p.transport !== 'ssh' : p.transport === 'mosh';
            setExtraFields(p, true);
            document.getElementById('project-bg').value = p.background;
            document.getElementById('project-bg-picker').value = p.background;
            document.getElementById('project-fg').value = p.foreground || '#ffffff';
            document.getElementById('project-fg-picker').value = p.foreground || '#ffffff';
            document.getElementById('delete-btn').style.display = 'block';
            document.getElementById('modal').classList.add('active');
        }

        // Form: "Also on <other machine>" names the non-home machine; the
        // tmux/mosh options only show when a Minerva or SSH-host window is
        // possible.
        function updateHostFields() {
            const ssh = document.getElementById('project-ssh').value.trim();
            const generic = !!ssh && ssh !== 'rm-mini';
            const home = ssh === 'rm-mini' ? 'mini' : document.getElementById('project-home').value;
            const other = home === 'mini' ? 'local' : 'mini';
            document.getElementById('project-both-label').textContent = `Also on ${HOST_ICON[other]} ${HOST_NAME[other]}`;
            document.getElementById('both-group').style.display = generic ? 'none' : '';
            const both = document.getElementById('project-both').checked;
            document.getElementById('remote-opts').style.display = (generic || home === 'mini' || both) ? '' : 'none';
        }

        function setExtraFields(p, editing) {
            document.getElementById('project-area').value = areaOf(p);
            const home = homeOf(p);
            document.getElementById('project-home').value = home === 'mini' ? 'mini' : 'local';
            document.getElementById('project-tmux-session').value = p.tmux_session || '';
            document.getElementById('project-setup').value = p.setup || '';
            document.getElementById('project-sync-extra').value = (p.sync_extra || []).join(', ');
            document.getElementById('project-forward-ports').value = portsText(parsePorts(p.forward_ports));
            document.getElementById('project-both').checked = hostsOf(p).length > 1;
            updateHostFields();
            const nv = needsVpnOf(p);
            document.querySelectorAll('#project-form .needs-vpn').forEach(cb => cb.checked = nv.includes(cb.value));
            const other = editing ? otherHostOf(p) : null;
            document.getElementById('move-group').style.display = other ? '' : 'none';
            document.getElementById('move-panel').style.display = 'none';
            document.getElementById('move-log').innerHTML = '';
            if (other) {
                document.getElementById('move-btn').textContent = `Move to ${HOST_NAME[other]}…`;
                document.getElementById('move-go').textContent = `Move to ${HOST_NAME[other]}`;
                document.getElementById('move-desc').textContent =
                    `Brings the ${HOST_NAME[other]} copy up to date (git clone/pull, or rsync if not a git repo), ` +
                    `copies extra files, runs setup, syncs Claude memory, then makes ${HOST_NAME[other]} its home. ` +
                    `Refuses if the ${HOST_NAME[home]} copy has uncommitted or unpushed work.`;
            }
        }

        function toggleMovePanel() {
            const el = document.getElementById('move-panel');
            el.style.display = el.style.display === 'none' ? '' : 'none';
        }

        function logStepsHtml(r) {
            return (r.log || []).map(st => {
                const list = (title, items, open) => items && items.length
                    ? `<details${open && items.length <= 40 ? ' open' : ''}><summary>${title} (${items.length})</summary>` +
                      `<div class="mono">${items.map(escapeHtml).join('\n')}</div></details>` : '';
                return `<div class="ms${st.ok ? '' : ' bad'}">${st.ok ? '✓' : '✗'} <b>${escapeHtml(st.step)}</b>` +
                       (st.detail ? ' — ' + escapeHtml(st.detail) : '') + '</div>' +
                       list('files', st.files, true) + list('commits', st.commits, true) +
                       list('deleted', st.deleted, true) + list('changes', st.items, true);
            }).join('');
        }
        function renderMoveLog(r) {
            const head = r.dry_run
                ? (r.ok ? '<div class="ms"><b>Dry run OK</b>: nothing was changed.</div>' : '<div class="ms bad"><b>Dry run: move would be refused.</b></div>')
                : (r.ok ? '<div class="ms"><b>Moved.</b></div>' : '<div class="ms bad"><b>Move stopped.</b></div>');
            document.getElementById('move-log').innerHTML = head + logStepsHtml(r);
        }

        async function runMove(dry) {
            const idx = parseInt(document.getElementById('edit-index').value);
            const p = projects[idx];
            const to = p && otherHostOf(p);
            if (!to) return;
            if (!dry && !confirm(`Move "${p.name}" to ${HOST_NAME[to]} (and make it the home)?`)) return;
            const btns = ['move-dry', 'move-go'].map(id => document.getElementById(id));
            btns.forEach(b => b.disabled = true);
            document.getElementById('move-log').innerHTML = `<div class="ms">${dry ? 'Checking' : 'Moving'}… (this can take a while)</div>`;
            try {
                const res = await fetch('/api/move', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ name: p.name, to, dry_run: dry })
                });
                const r = await res.json();
                renderMoveLog(r);
                if (!dry && (r.log || []).some(st => st.step === 'set home')) {
                    await loadProjects();
                    const np = projects.findIndex(x => x.name === p.name);
                    if (np >= 0) {
                        document.getElementById('edit-index').value = np;
                        document.getElementById('project-home').value = homeOf(projects[np]) === 'mini' ? 'mini' : 'local';
                        const other = otherHostOf(projects[np]);
                        if (other) {
                            document.getElementById('move-btn').textContent = `Move to ${HOST_NAME[other]}…`;
                            document.getElementById('move-go').textContent = `Move to ${HOST_NAME[other]}`;
                        }
                    }
                    pollMini();
                }
            } catch (e) {
                document.getElementById('move-log').innerHTML = `<div class="ms bad">✗ request failed: ${escapeHtml(String(e))}</div>`;
            } finally {
                btns.forEach(b => b.disabled = false);
            }
        }

        function closeModal() {
            document.getElementById('modal').classList.remove('active');
        }

        // ---- Sync dialog: bring the other copy up to date; home unchanged ----
        let syncState = null;   // {name, dir, checkedKey, busy}
        const syncKinds = {};   // project name -> 'git' | 'folder' (learned from a Check)
        function syncKey() { return syncState.dir + '|' + document.getElementById('sync-unc').checked; }
        function openSyncModal(index, dir, unc) {
            const p = projects[index];
            if (!p || !otherHostOf(p)) return;
            const home = homeOf(p);
            syncState = { name: p.name, dir: dir || (home === 'mini' ? 'to_local' : 'to_mini'),
                          checkedKey: null, busy: false };
            document.getElementById('sync-title').textContent = `⇄ Sync ${p.name}`;
            document.getElementById('sync-sub').textContent =
                `Home: ${HOST_NAME[home]}. Brings the other copy up to date; the home doesn't change.`;
            document.getElementById('sync-unc').checked = !!unc;
            document.getElementById('sync-unc-wrap').style.display = syncKinds[p.name] === 'folder' ? 'none' : '';
            document.getElementById('sync-log').innerHTML = '';
            setSyncDir(syncState.dir);
            document.getElementById('sync-modal').classList.add('active');
        }
        function openSyncFromWarn(index) {
            const p = projects[index];
            const w = p && miniInfo && (miniInfo.dirty || {})[p.name];
            if (!w) return openSyncModal(index);
            openSyncModal(index, w.host === 'mini' ? 'to_local' : 'to_mini', true);
        }
        function closeSyncModal() {
            if (syncState && syncState.busy) return;
            document.getElementById('sync-modal').classList.remove('active');
        }
        function setSyncDir(d) {
            if (!syncState || syncState.busy) return;
            syncState.dir = d;
            document.querySelectorAll('#sync-dir button').forEach(b => b.classList.toggle('active', b.dataset.d === d));
            syncParamsChanged();
        }
        function syncParamsChanged() {
            if (!syncState) return;
            const go = document.getElementById('sync-go');
            go.disabled = syncState.checkedKey !== syncKey();
            const [src, dst] = syncState.dir === 'to_mini' ? ['Local', 'Minerva'] : ['Minerva', 'Local'];
            go.textContent = `Sync ${src} → ${dst}`;
            const unc = document.getElementById('sync-unc').checked;
            document.getElementById('sync-note').textContent = unc
                ? `Git: both copies must be on the same branch and commit and the ${dst} copy must be clean; ` +
                  `then the ${src} copy's modified, untracked and deleted files are mirrored (never .git or ignored files).`
                : `Git: committed work only (the ${src} copy must be clean and pushed; the ${dst} copy is cloned or ` +
                  `fast-forwarded, never switched to another branch). Plain folders: rsync without deletes. Run Check first.`;
        }
        async function runSync(dry) {
            if (!syncState || syncState.busy) return;
            const key = syncKey();
            if (!dry && syncState.checkedKey !== key) return;
            const unc = document.getElementById('sync-unc').checked;
            const [src, dst] = syncState.dir === 'to_mini' ? ['Local', 'Minerva'] : ['Minerva', 'Local'];
            if (!dry && !confirm(`Sync "${syncState.name}" ${src} → ${dst}` + (unc ? ' including uncommitted changes' : '') + '?')) return;
            const btns = ['sync-check', 'sync-go'].map(id => document.getElementById(id));
            btns.forEach(b => b.disabled = true);
            syncState.busy = true;
            const log = document.getElementById('sync-log');
            log.innerHTML = `<div class="ms">${dry ? 'Checking' : 'Syncing'}… (this can take a while)</div>`;
            let r = null;
            try {
                const res = await fetch('/api/sync', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ name: syncState.name, direction: syncState.dir,
                                           include_uncommitted: unc, dry_run: dry })
                });
                r = await res.json();
                const kind = (r.plan || {}).kind;
                if (kind) syncKinds[syncState.name] = kind === 'folder' ? 'folder' : 'git';
                if (kind === 'folder') {
                    document.getElementById('sync-unc').checked = false;
                    document.getElementById('sync-unc-wrap').style.display = 'none';
                }
                const head = dry
                    ? (r.ok ? `<div class="ms"><b>Check OK</b>: nothing was changed. Review the plan, then Sync.</div>`
                            : '<div class="ms bad"><b>Sync would be refused.</b></div>')
                    : (r.ok ? `<div class="ms"><b>Synced ${src} → ${dst}.</b></div>` : '<div class="ms bad"><b>Sync stopped.</b></div>');
                log.innerHTML = head + logStepsHtml(r);
            } catch (e) {
                log.innerHTML = `<div class="ms bad">✗ request failed: ${escapeHtml(String(e))}</div>`;
            } finally {
                syncState.busy = false;
                syncState.checkedKey = (dry && r && r.ok) ? syncKey() : null;
                btns[0].disabled = false;
                syncParamsChanged();
                if (!dry) pollMini();
            }
        }
        function openMoveFromSync() {
            if (!syncState || syncState.busy) return;
            const i = projects.findIndex(x => x.name === syncState.name);
            closeSyncModal();
            if (i < 0) return;
            openEditModal(i);
            document.getElementById('move-panel').style.display = '';
            document.getElementById('move-group').scrollIntoView({ block: 'center' });
        }

        document.getElementById('project-bg-picker').addEventListener('input', (e) => {
            document.getElementById('project-bg').value = e.target.value;
        });

        document.getElementById('project-bg').addEventListener('input', (e) => {
            if (/^#[0-9a-fA-F]{6}$/.test(e.target.value)) {
                document.getElementById('project-bg-picker').value = e.target.value;
            }
        });

        document.getElementById('project-fg-picker').addEventListener('input', (e) => {
            document.getElementById('project-fg').value = e.target.value;
        });

        document.getElementById('project-fg').addEventListener('input', (e) => {
            if (/^#[0-9a-fA-F]{6}$/.test(e.target.value)) {
                document.getElementById('project-fg-picker').value = e.target.value;
            }
        });

        document.getElementById('project-form').addEventListener('submit', async (e) => {
            e.preventDefault();

            let ssh = document.getElementById('project-ssh').value.trim();
            let home = document.getElementById('project-home').value;
            if (ssh === 'rm-mini') { ssh = ''; home = 'mini'; }   // the mini is a home, not a generic ssh
            const directory = document.getElementById('project-directory').value.trim();

            if (!ssh && !directory) {
                alert('Please specify either a directory or SSH command');
                return;
            }

            const index = parseInt(document.getElementById('edit-index').value);
            // Spread the existing entry first so config-only fields the form
            // doesn't know about (e.g. "command") survive an edit-and-save.
            const project = {
                ...(index >= 0 ? projects[index] : {}),
                name: document.getElementById('project-name').value,
                icon: document.getElementById('project-icon').value || '📁',
                directory: directory,
                ssh: ssh || null,
                tmux: document.getElementById('project-tmux').checked,
                transport: document.getElementById('project-mosh').checked ? 'mosh' : 'ssh',
                background: document.getElementById('project-bg').value,
                foreground: document.getElementById('project-fg').value || '#ffffff',
                area: document.getElementById('project-area').value,
                home: home
            };
            if (ssh) delete project.hosts;
            else project.hosts = document.getElementById('project-both').checked ? ['local', 'mini'] : [home];
            const opt = (key, val) => { if (val) project[key] = val; else delete project[key]; };
            opt('tmux_session', document.getElementById('project-tmux-session').value.trim());
            opt('setup', document.getElementById('project-setup').value.trim());
            const extra = document.getElementById('project-sync-extra').value.split(',').map(x => x.trim()).filter(Boolean);
            opt('sync_extra', extra.length ? extra : null);
            const fwd = parsePorts(document.getElementById('project-forward-ports').value);
            opt('forward_ports', fwd.length ? fwd : null);
            const needVpn = [...document.querySelectorAll('#project-form .needs-vpn:checked')].map(cb => cb.value);
            opt('needs_vpn', needVpn.length ? needVpn : null);

            if (index >= 0) {
                projects[index] = project;
            } else {
                projects.push(project);
            }

            await saveProjects();
            closeModal();
            renderCards();
        });

        document.getElementById('delete-btn').addEventListener('click', async () => {
            const index = parseInt(document.getElementById('edit-index').value);
            if (index >= 0 && confirm('Delete this project?')) {
                projects.splice(index, 1);
                await saveProjects();
                closeModal();
                renderCards();
            }
        });

        async function saveProjects() {
            await fetch('/api/projects', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(projects)
            });
        }

        document.getElementById('modal').addEventListener('click', (e) => {
            if (e.target.id === 'modal') closeModal();
        });

        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') closeModal();
        });

        // ---- Status view ----
        const STATUS_UI = {
            blocked: { glyph: '🔴', label: 'blocked', color: '#dc2626' },
            active:  { glyph: '🟢', label: 'active',  color: '#16a34a' },
            paused:  { glyph: '🟡', label: 'paused',  color: '#ca8a04' },
            done:    { glyph: '✅', label: 'done',    color: '#3b82f6' },
        };
        let statusCards = [];
        let statusSelected = -1;
        let statusLoaded = false;

        function switchView(name) {
            for (const v of ['cockpit', 'launcher', 'status']) {
                document.getElementById('view-' + v).style.display = (v === name) ? '' : 'none';
                document.getElementById('tab-' + v).classList.toggle('active', v === name);
            }
            if (name === 'status' && !storybookLoaded) loadStorybook();
            if (name === 'launcher') pollMini();
        }

        // ---- Storybook (git-history timeline) ----
        let storybookLoaded = false;
        let sbOverview = [];
        let sbCurrentProject = null;
        let sbSkip = 0;

        // --- Phase 2: lazy, throttled AI summary fetching ---
        const SB_SUMMARY_CONCURRENCY = 3;   // at most 3 in-flight calls
        const SB_SUMMARY_AUTOBATCH = 18;    // auto-fetch this many per view/page
        let sbSummaryQueue = [];
        let sbSummaryActive = 0;
        let sbSummaryToken = 0;             // bumped on project switch to cancel stale jobs
        const sbSummarySeen = new Set();    // project|sha already requested this session

        function resetSummaries() {
            sbSummaryToken++;
            sbSummaryQueue = [];
        }

        function enqueueSummaries(project, shas) {
            const token = sbSummaryToken;
            for (const sha of shas) {
                if (!sha) continue;
                const key = project + '|' + sha;
                if (sbSummarySeen.has(key)) continue;   // cached in-session already
                sbSummarySeen.add(key);
                sbSummaryQueue.push({ project, sha, token });
            }
            pumpSummaries();
        }

        function pumpSummaries() {
            while (sbSummaryActive < SB_SUMMARY_CONCURRENCY && sbSummaryQueue.length) {
                const job = sbSummaryQueue.shift();
                if (job.token !== sbSummaryToken) continue;   // stale (project switched)
                sbSummaryActive++;
                fetchSummary(job).catch(() => {}).finally(() => {
                    sbSummaryActive--;
                    pumpSummaries();
                });
            }
        }

        function sbSummaryEl(sha) {
            return document.querySelector('.sb-c-summary[data-sha="' + sha + '"]');
        }

        async function fetchSummary(job) {
            if (job.token !== sbSummaryToken) return;
            const el = sbSummaryEl(job.sha);
            if (el) { el.className = 'sb-c-summary loading'; el.textContent = 'generating…'; }
            let data = null;
            try {
                const res = await fetch('/api/storybook/summary?project=' +
                    encodeURIComponent(job.project) + '&sha=' + encodeURIComponent(job.sha));
                data = await res.json();
            } catch (err) { data = null; }
            if (job.token !== sbSummaryToken) return;
            const target = sbSummaryEl(job.sha);
            if (!target) return;
            if (data && data.summary) {
                target.className = 'sb-c-summary done';
                target.innerHTML = renderSummaryMd(data.summary);
            } else {
                target.className = 'sb-c-summary error';
                target.textContent = 'summary unavailable';
            }
        }

        // Minimal, safe markdown: bullet lists + paragraphs + inline bold/code.
        function renderSummaryMd(text) {
            const lines = (text || '').replace(/\r/g, '').split('\n');
            let html = '';
            let inList = false;
            for (const raw of lines) {
                const line = raw.trim();
                const bullet = /^[-*•]\s+(.*)/.exec(line);
                if (bullet) {
                    if (!inList) { html += '<ul>'; inList = true; }
                    html += '<li>' + sbMdInline(bullet[1]) + '</li>';
                } else {
                    if (inList) { html += '</ul>'; inList = false; }
                    if (line) html += '<p>' + sbMdInline(line) + '</p>';
                }
            }
            if (inList) html += '</ul>';
            return html || ('<p>' + escapeHtml(text) + '</p>');
        }
        function sbMdInline(s) {
            s = escapeHtml(s);
            s = s.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
            s = s.replace(/`([^`]+)`/g, '<code>$1</code>');
            return s;
        }

        function sbRel(epoch) {
            if (!epoch) return '';
            const s = Date.now() / 1000 - epoch;
            if (s < 60) return 'just now';
            if (s < 3600) return Math.floor(s / 60) + 'm ago';
            if (s < 86400) return Math.floor(s / 3600) + 'h ago';
            if (s < 604800) return Math.floor(s / 86400) + 'd ago';
            if (s < 2592000) return Math.floor(s / 604800) + 'w ago';
            if (s < 31536000) return Math.floor(s / 2592000) + 'mo ago';
            return Math.floor(s / 31536000) + 'y ago';
        }

        async function loadStorybook(manual) {
            storybookLoaded = true;
            const btn = document.getElementById('sb-refresh');
            if (manual && btn) btn.classList.add('spinning');
            const ov = document.getElementById('sb-overview');
            if (!sbOverview.length) ov.innerHTML = '<div class="sb-empty">Loading…</div>';
            try {
                const res = await fetch('/api/storybook/overview');
                sbOverview = await res.json();
            } catch (err) {
                sbOverview = [];
            } finally {
                if (btn) btn.classList.remove('spinning');
            }
            // If we were viewing a project timeline, refresh it; else the overview.
            if (sbCurrentProject) {
                openTimeline(sbCurrentProject);
            } else {
                renderOverview();
            }
            const upd = document.getElementById('sb-updated');
            if (upd) upd.textContent = 'Updated ' + new Date().toLocaleTimeString();
        }

        function renderOverview() {
            sbCurrentProject = null;
            document.getElementById('sb-back').style.display = 'none';
            document.getElementById('sb-title').textContent = 'Storybook';
            document.getElementById('sb-timeline').style.display = 'none';
            const ov = document.getElementById('sb-overview');
            ov.style.display = '';
            if (!sbOverview.length) {
                ov.innerHTML = '<div class="sb-empty">No git repositories found.</div>';
                return;
            }
            ov.innerHTML = sbOverview.map((r, i) => {
                const last = r.last_subject
                    ? `<div class="sb-last">${escapeHtml(r.last_subject)}</div>`
                    : '<div class="sb-nocommit">no commits yet</div>';
                const when = r.last_commit_epoch
                    ? `<span class="sb-when">${sbRel(r.last_commit_epoch)}</span>` : '';
                return `<div class="sb-card" onclick="openTimelineIdx(${i})">
                    <span class="sb-icon" style="background:${escapeHtml(r.background || '#16213e')}">${r.icon || '📁'}</span>
                    <div class="sb-body">
                        <div class="sb-name" style="color:${sbNameColor(r)}">${escapeHtml(r.name)}</div>
                        ${last}
                    </div>
                    ${when}
                </div>`;
            }).join('');
        }

        // Lighten a #rrggbb toward white until it clears a legibility floor so
        // dark terminal-background project colors stay readable on the dark UI.
        function sbNameColor(r) {
            let hex = (r.foreground && r.foreground !== '#ffffff')
                ? r.foreground : (r.background || '#c4b5fd');
            const m = /^#?([0-9a-f]{6})$/i.exec(hex);
            if (!m) return '#e2e8f0';
            let n = parseInt(m[1], 16);
            let rr = (n >> 16) & 255, gg = (n >> 8) & 255, bb = n & 255;
            // Perceived luminance; if too dark, blend toward white.
            let lum = 0.299 * rr + 0.587 * gg + 0.114 * bb;
            if (lum < 150) {
                const t = (150 - lum) / 255 + 0.25;
                rr = Math.round(rr + (255 - rr) * t);
                gg = Math.round(gg + (255 - gg) * t);
                bb = Math.round(bb + (255 - bb) * t);
            }
            return `rgb(${rr},${gg},${bb})`;
        }

        function openTimelineIdx(i) {
            const r = sbOverview[i];
            if (r) openTimeline(r.name);
        }

        async function openTimeline(name, skip) {
            sbCurrentProject = name;
            sbSkip = skip || 0;
            document.getElementById('sb-overview').style.display = 'none';
            document.getElementById('sb-back').style.display = '';
            document.getElementById('sb-title').textContent = name;
            const tl = document.getElementById('sb-timeline');
            tl.style.display = '';
            if (!sbSkip) tl.innerHTML = '<div class="sb-empty">Loading commits…</div>';
            let commits = [];
            try {
                const res = await fetch('/api/storybook?project=' + encodeURIComponent(name) +
                                        '&skip=' + sbSkip);
                commits = await res.json();
            } catch (err) { commits = []; }
            renderTimeline(commits, sbSkip > 0);
            // Cancel any in-flight jobs from a prior project, then lazily fetch
            // summaries for just the first visible batch (cached ones return fast).
            resetSummaries();
            enqueueSummaries(name, (commits || []).slice(0, SB_SUMMARY_AUTOBATCH).map(c => c.sha));
        }

        function commitHtml(c) {
            const stat = `<span class="sb-c-stat"><span class="files">${c.files_changed}f</span> ` +
                `<span class="add">+${c.insertions}</span> <span class="del">−${c.deletions}</span></span>`;
            const body = c.body
                ? `<div class="sb-c-body">${escapeHtml(c.body)}</div>` : '';
            return `<div class="sb-commit">
                <div class="sb-c-top">
                    <span class="sb-c-sha">${escapeHtml(c.short_sha)}</span>
                    <span class="sb-c-when">${escapeHtml(c.author_relative)}</span>
                    ${stat}
                    <span class="sb-c-author">${escapeHtml(c.author_name)}</span>
                </div>
                <div class="sb-c-subject">${escapeHtml(c.subject)}</div>
                ${body}
                <div class="sb-c-summary pending" data-sha="${escapeHtml(c.sha)}">summary pending</div>
            </div>`;
        }

        function renderTimeline(commits, append) {
            const tl = document.getElementById('sb-timeline');
            if (!append && (!commits || !commits.length)) {
                tl.innerHTML = '<div class="sb-empty">No commit history for this project.</div>';
                return;
            }
            const html = (commits || []).map(commitHtml).join('');
            const more = (commits && commits.length >= 100)
                ? `<button class="btn btn-secondary sb-loadmore" onclick="loadOlder()">Load older ↓</button>`
                : '';
            if (append) {
                const btn = tl.querySelector('.sb-loadmore');
                if (btn) btn.remove();
                tl.insertAdjacentHTML('beforeend', html + more);
            } else {
                tl.innerHTML = html + more;
            }
        }

        async function loadOlder() {
            if (!sbCurrentProject) return;
            sbSkip += 100;
            let commits = [];
            try {
                const res = await fetch('/api/storybook?project=' +
                    encodeURIComponent(sbCurrentProject) + '&skip=' + sbSkip);
                commits = await res.json();
            } catch (err) { commits = []; }
            renderTimeline(commits, true);
            // Fetch summaries for the newly revealed older batch too.
            enqueueSummaries(sbCurrentProject,
                (commits || []).slice(0, SB_SUMMARY_AUTOBATCH).map(c => c.sha));
        }

        function showOverview() {
            renderOverview();
        }

        async function loadStatus(manual) {
            statusLoaded = true;
            const btn = document.getElementById('status-refresh');
            // Remember which project is selected so a refresh doesn't lose it.
            const prevName = statusSelected >= 0 && statusCards[statusSelected]
                ? statusCards[statusSelected].project : null;
            if (manual && btn) btn.classList.add('spinning');
            if (!statusCards.length) {
                document.getElementById('status-list').innerHTML =
                    '<div class="status-empty">Loading…</div>';
            }
            try {
                const res = await fetch('/api/status');
                statusCards = await res.json();
            } catch (err) {
                statusCards = [];
            } finally {
                if (btn) btn.classList.remove('spinning');
            }
            // Most recently updated first.
            statusCards.sort((a, b) => (Date.parse(b.updated) || 0) - (Date.parse(a.updated) || 0));
            // Restore the previous selection by project name (index may have shifted).
            statusSelected = prevName
                ? statusCards.findIndex(c => c.project === prevName) : -1;
            renderStatusList();
            if (statusSelected >= 0) selectStatus(statusSelected);
            const upd = document.getElementById('status-updated');
            if (upd) upd.textContent = 'Updated ' + new Date().toLocaleTimeString();
        }

        function ago(iso) {
            const t = Date.parse(iso);
            if (isNaN(t)) return iso || '';
            const s = (Date.now() - t) / 1000;
            if (s < 3600) return Math.floor(s / 60) + 'm ago';
            if (s < 86400) return Math.floor(s / 3600) + 'h ago';
            return Math.floor(s / 86400) + 'd ago';
        }

        function renderStatusList() {
            const list = document.getElementById('status-list');
            if (!statusCards.length) {
                list.innerHTML = '<div class="status-empty">No status cards found.<br>' +
                    'Run "save state" in a project.</div>';
                return;
            }
            list.innerHTML = statusCards.map((c, i) => {
                const ui = STATUS_UI[c.status] || { glyph: '⚪' };
                return `<div class="status-item ${i === statusSelected ? 'active' : ''}" onclick="selectStatus(${i})">
                    <span class="glyph">${ui.glyph}</span>
                    <span class="si-name">${escapeHtml(c.project || '?')}</span>
                    <span class="si-age">${ago(c.updated)}</span>
                </div>`;
            }).join('');
        }

        function renderDetails(md) {
            let h = escapeHtml(md || '');
            h = h.replace(/`([^`]+)`/g, '<code>$1</code>');
            h = h.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
            h = h.replace(/\n/g, '<br>');
            return h;
        }

        function field(k, v) {
            if (!v) return '';
            return `<div class="sd-field"><div class="k">${k}</div><div class="v">${escapeHtml(v)}</div></div>`;
        }

        function selectStatus(i) {
            statusSelected = i;
            renderStatusList();
            const c = statusCards[i];
            const ui = STATUS_UI[c.status] || { glyph: '⚪', label: c.status, color: '#64748b' };
            const detail = document.getElementById('status-detail');
            detail.innerHTML = `
                <div class="sd-head">
                    <span>${ui.glyph}</span>
                    <h2>${escapeHtml(c.project || '?')}</h2>
                    <span class="sd-badge" style="background:${ui.color};color:#fff">${ui.label}</span>
                </div>
                <div class="sd-meta">${escapeHtml(c.machine || '')} · ${escapeHtml(c.pwd || '')} · ${escapeHtml(c.repo || '')} @ ${escapeHtml(c.branch || '')} · updated ${ago(c.updated)}</div>
                <div class="sd-fields">
                    ${field('Focus', c.focus)}
                    ${field('Blocker', c.blocker)}
                    ${field('Next', c.next)}
                </div>
                ${c.details ? `<div class="sd-details">${renderDetails(c.details)}</div>` : ''}
                <div class="sd-launch">
                    <button class="btn btn-secondary" onclick="launchStatus(${i})">🖥️ Open in Ghostty</button>
                </div>
                <div id="sd-history"></div>
            `;
            loadHistory(c.project);
        }

        async function loadHistory(project) {
            const el = document.getElementById('sd-history');
            if (!el) return;
            el.innerHTML = '<div class="sd-hist-head">Loading history…</div>';
            let hist = [];
            try {
                const r = await fetch('/api/history?project=' + encodeURIComponent(project));
                hist = await r.json();
            } catch (e) { el.innerHTML = ''; return; }
            const past = hist.slice(1);  // [0] is the current card, already shown above
            if (!past.length) { el.innerHTML = '<div class="sd-hist-head">No earlier saves</div>'; return; }
            el.innerHTML = '<div class="sd-hist-head">History · ' + past.length +
                ' earlier save' + (past.length > 1 ? 's' : '') + '</div>' +
                past.map(c => {
                    const ui = STATUS_UI[c.status] || { glyph: '⚪' };
                    return `<details class="sd-hist-item">
                        <summary><span>${ui.glyph}</span><span class="sd-hist-when">${ago(c.updated)}</span><span class="sd-hist-focus">${escapeHtml(c.focus || '')}</span></summary>
                        <div class="sd-hist-body">
                            ${c.blocker ? '<div class="sd-hist-line"><span class="k">Blocker</span> ' + escapeHtml(c.blocker) + '</div>' : ''}
                            ${c.next ? '<div class="sd-hist-line"><span class="k">Next</span> ' + escapeHtml(c.next) + '</div>' : ''}
                            ${c.details ? '<div class="sd-hist-details">' + renderDetails(c.details) + '</div>' : ''}
                            <div class="sd-hist-line"><span class="k">Branch</span> ${escapeHtml(c.branch || '')}</div>
                        </div>
                    </details>`;
                }).join('');
        }

        async function launchStatus(i) {
            const c = statusCards[i];
            await fetch('/api/launch', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ directory: c.pwd || '~', background: '#16213e', foreground: '#ffffff', title: c.project || null })
            });
        }

        // Silently refresh the storybook view every 2 minutes (only when it's
        // visible and the tab is focused, to avoid needless git work in the bg).
        setInterval(() => {
            const visible = document.getElementById('view-status').style.display !== 'none';
            if (visible && !document.hidden && storybookLoaded) loadStorybook(false);
        }, 120000);

        // ---- Cockpit (live agent status) ----
        const CUI = {
          needs_input:{l:'needs you',c:'need'},
          working:{l:'working',c:'working'},
          done:{l:'done',c:'done'},
          starting:{l:'starting',c:'starting'},
          stale:{l:'stale',c:'stale'},
          idle:{l:'done',c:'done'},
        };
        const CORDER = {needs_input:0, working:1, starting:2, done:3, idle:3, stale:4};
        // Context-size nudge thresholds (tokens): amber = time to /compact,
        // red = context limit territory.
        const CTX_WARN = 150000, CTX_CRIT = 185000;
        let cockpitTimer = null;
        let staleSids = [];     // sids of currently-stale cards (for bulk close)
        let manualOrder = [];   // session_id[] — user's drag order
        let cpBusy = false;     // editing a label or dragging → pause re-render

        function agoSec(a){ if(a==null) return ''; a=Math.max(0,a|0);
          if(a<60) return a+'s'; if(a<3600) return (a/60|0)+'m'; return (a/3600|0)+'h'; }
        function fmtTok(n){ if(!n) return '';
          return n>=1000 ? (n/1000).toFixed(n>=100000?0:1).replace(/\.0$/,'')+'k' : ''+n; }
        function shortModel(m){ return (m||'').replace(/^claude-/,'').replace(/-\d{6,}$/,''); }
        function hexA(hex, a){ hex=(hex||'').replace('#','');
          if(hex.length===3) hex=hex.split('').map(c=>c+c).join('');
          if(hex.length!==6) return `rgba(136,136,136,${a})`;
          const n=parseInt(hex,16);
          return `rgba(${(n>>16)&255},${(n>>8)&255},${n&255},${a})`; }
        function orderIndex(sid){ const i = manualOrder.indexOf(sid); return i<0 ? 1e6 : i; }
        // Stable distinct hue per machine name (name-hash into a fixed,
        // well-separated palette) so tags/strip entries are recognizable at a
        // glance. Mac (local) stays neutral/dim and never uses these.
        const MHUES = [185, 268, 38, 322, 145, 90, 15];  // cyan violet amber magenta green lime rust
        function machineHue(name){
          let h = 0;
          for(const ch of String(name||'')) h = ((h*31) + ch.charCodeAt(0)) >>> 0;
          return MHUES[h % MHUES.length];
        }

        async function saveUI(patch){
          try {
            const r = await fetch('/api/ui', {method:'POST',
              headers:{'Content-Type':'application/json'}, body:JSON.stringify(patch)});
            const ui = await r.json();
            if(ui && ui.order) manualOrder = ui.order;
          } catch(e){}
        }

        const PMODES = {plan:{t:'plan',c:'pm-plan'},
                        acceptEdits:{t:'auto-edit',c:'pm-auto'},
                        bypassPermissions:{t:'BYPASS',c:'pm-bypass'}};

        // Everything a card renders, precomputed once per session per tick so
        // the full-rebuild and in-place-patch paths share identical values.
        function cardBits(s, isLocal){
          const ui = CUI[s.state] || {l:s.state, c:'stale'};
          const cwd = s.cwd || '';
          const color = s.window_color || '#888888';
          // Remote sessions are focusable too. Candidates, in order:
          // (1) launch_title — for remote this is the launcher SSH project
          //     name joined server-side by ssh target, i.e. the LOCKED local
          //     window title the sessions live in;
          // (2) title_hint — Claude's ai-title passes through ssh, so it
          //     matches manually-SSHed unlocked windows;
          // (3) ssh-process discovery (server adds the host's ssh target;
          //     Hammerspoon finds the interactive `ssh <target>` and focuses
          //     the terminal window that owns it) — so remote cards on a
          //     known host are always focusable.
          // Remote candidates skip the cwd basename (a remote path fragment
          // could false-match an unrelated local window) and the display-name
          // override (never a real window title).
          const focusTitle = (isLocal ? (s.launch_title || s.window_name || '')
                                      : (s.launch_title || '')).trim();
          const cwdBase = isLocal
            ? (cwd.replace(/\/+$/,'').split('/').pop() || '').trim() : '';
          const focusHint = (s.title_hint || '').trim();
          const canFocus = !!(focusTitle || cwdBase || focusHint || !isLocal);
          const pmInfo = PMODES[s.permission_mode];
          const ctxCls = s.context_tokens>=CTX_CRIT ? ' ctx-crit'
                       : s.context_tokens>=CTX_WARN ? ' ctx-warn' : '';
          const marker = s.state==='working'
            ? '<span class="work-pip"></span>' : '<span class="sdot"></span>';
          const stCore = marker
            + `<span class="state">${escapeHtml(ui.l)}</span>`
            + (pmInfo ? `<span class="pmode ${pmInfo.c}" title="permission mode: ${escapeHtml(s.permission_mode)}">${pmInfo.t}</span>` : '')
            + ((s.subagents>0) ? `<span class="subs">▷ ${s.subagents} sub${s.subagents>1?'s':''}</span>` : '')
            + (s.context_tokens ? `<span class="ctx${ctxCls}" title="context tokens / model${ctxCls?' — time to /compact':''}">${fmtTok(s.context_tokens)}${s.model?(' · '+escapeHtml(shortModel(s.model))):''}</span>` : '');
          return {
            sid: s.session_id || '',
            cls: `scard s-${ui.c}${canFocus?' focusable':''}`,
            canFocus,
            ord: CORDER[s.state] ?? 9,
            stale: s.state === 'stale',
            mtag: s.machine || '?',
            mtagCls: isLocal ? 'mtag-local' : 'mtag-remote',
            mtagStyle: isLocal ? '' : (h =>
              `color:hsl(${h},70%,72%);background:hsla(${h},85%,55%,.14);` +
              `box-shadow:0 0 0 1px hsla(${h},80%,60%,.45) inset;`)(machineHue(s.machine)),
            ft: focusTitle, fa: cwdBase, fh: focusHint,
            name: s.window_name || s.project || '?',
            cwd, color,
            // Header band: flat solid fill of the session's assigned color.
            headStyle: `background:${color};`,
            stCore,
            age: agoSec(s.age),
            // Displayed conversation title: user's manual override wins, then
            // Claude Code's AI task summary (title_hint — refreshes on hooks),
            // then the first-prompt fallback. AI titles are far more descriptive
            // than an opening prompt like "reorient yourself to this repo".
            label: s.custom_title || (s.title_hint||'').trim() || s.title || '',
            lastp: s.last_prompt || '',
            activity: s.activity || '',
            detail: s.detail || '',
          };
        }

        // Fingerprint of the last full render, and the bits it applied, so the
        // 1.5s poll can patch in place instead of nuking innerHTML — rebuilding
        // destroys the node under the cursor and makes it flicker arrow<->hand.
        let cockpitRoster = '';
        let appliedBits = {};   // sid -> bits last written to the DOM

        function patchCard(card, b){
          // A tick fetched before enterEdit can land mid-edit (cpBusy only
          // gates the start of a tick) — never touch a card being edited.
          if(card.classList.contains('editing')) return;
          const prev = appliedBits[b.sid] || {};
          if(prev.cls !== b.cls) card.className = b.cls;
          if(prev.ft !== b.ft) card.dataset.ft = b.ft;
          if(prev.fa !== b.fa) card.dataset.fa = b.fa;
          if(prev.fh !== b.fh) card.dataset.fh = b.fh;
          if(prev.name !== b.name){
            const el = card.querySelector('.pname'); if(el) el.textContent = b.name;
          }
          if(prev.headStyle !== b.headStyle){
            const el = card.querySelector('.proj'); if(el) el.setAttribute('style', b.headStyle);
          }
          if(prev.color !== b.color){
            const el = card.querySelector('.swatchpick'); if(el) el.value = b.color;
          }
          const st = card.querySelector('.st');
          if(st){
            if(prev.stCore !== b.stCore){
              st.innerHTML = b.stCore + `<span class="age">${escapeHtml(b.age)}</span>`;
            } else if(prev.age !== b.age){
              const el = st.querySelector('.age'); if(el) el.textContent = b.age;
            }
          }
          if(prev.label !== b.label){
            const el = card.querySelector('.title'); if(el) el.textContent = b.label;
          }
          if(prev.lastp !== b.lastp){
            const el = card.querySelector('.lastprompt'); if(el) el.textContent = b.lastp;
          }
          if(prev.activity !== b.activity){
            const el = card.querySelector('.activity'); if(el) el.textContent = b.activity;
          }
          if(prev.detail !== b.detail){
            const el = card.querySelector('.detail');
            if(el){ el.textContent = b.detail || ' '; el.title = b.detail; }
          }
          if(prev.cwd !== b.cwd){
            const el = card.querySelector('.cwd'); if(el) el.textContent = b.cwd;
          }
          appliedBits[b.sid] = b;
        }

        function cardHTML(b){
          const colorinp = `<label class="swatch editonly" title="recolor" onclick="event.stopPropagation()"><input type="color" class="swatchpick" data-cwd="${escapeHtml(b.cwd)}" value="${escapeHtml(b.color)}"></label>`;
          const focusData = b.canFocus
            ? ` data-ft="${escapeHtml(b.ft)}" data-fa="${escapeHtml(b.fa)}" data-fh="${escapeHtml(b.fh)}"`
              + (b.mtagCls === 'mtag-remote' ? ` data-fm="${escapeHtml(b.mtag)}"` : '') : '';
          const lastp = b.lastp
            ? `<div class="lastprompt" title="your latest prompt">${escapeHtml(b.lastp)}</div>` : '';
          return `<div class="${b.cls}" draggable="true" data-sid="${escapeHtml(b.sid)}"${focusData}>
            <div class="proj" style="${b.headStyle}"><span class="pname" contenteditable="false" spellcheck="false" data-cwd="${escapeHtml(b.cwd)}">${escapeHtml(b.name)}</span>${colorinp}<span class="idtag">${escapeHtml(b.sid.slice(0,6))}</span><button class="xbtn" title="dismiss (respawns on next activity)" onclick="event.stopPropagation()">✕</button></div>
            <div class="st">${b.stCore}<span class="age">${escapeHtml(b.age)}</span></div>
            <div class="title" contenteditable="false" spellcheck="false" data-sid="${escapeHtml(b.sid)}">${escapeHtml(b.label)}</div>
            ${lastp}
            <div class="activity">${escapeHtml(b.activity)}</div>
            <div class="foot">
              <div class="detail" title="${escapeHtml(b.detail)}">${escapeHtml(b.detail)||'&nbsp;'}</div>
              <div class="footrow">
                <div class="cwd">${escapeHtml(b.cwd)}</div>
                <span class="mtag ${b.mtagCls}" style="${b.mtagStyle}" title="machine: ${escapeHtml(b.mtag)}">${escapeHtml(b.mtag)}</span>
              </div>
            </div>
          </div>`;
        }

        async function cockpitTick(){
          if(cpBusy) return;   // never clobber an in-progress edit / drag
          let data;
          try { data = await (await fetch('/api/live')).json(); }
          catch(e){ return; }
          const machines = data.machines || [];
          manualOrder = data.order || [];
          let need=0, work=0;
          // One unified card list across all machines (paused/unreachable
          // machines contribute nothing — their state lives in the strip).
          const allBits = [];
          for(const m of machines){
            for(const s of (m.sessions||[])){
              if(s.state==='needs_input') need++;
              if(s.state==='working') work++;
              allBits.push(cardBits(s, !!m.local));
            }
          }
          // Manual drag order first, then state priority.
          allBits.sort((a,b)=>{
            const oa=orderIndex(a.sid), ob=orderIndex(b.sid);
            return oa!==ob ? oa-ob : a.ord-b.ord;
          });
          const total = allBits.length;
          // Bulk "close stale" chip — shown only when stale cards exist.
          staleSids = allBits.filter(b=>b.stale).map(b=>b.sid);
          const csBtn = document.getElementById('close-stale');
          if(csBtn){
            csBtn.style.display = staleSids.length ? '' : 'none';
            csBtn.textContent = `✕ close stale (${staleSids.length})`;
          }
          // Structural fingerprint: machine strip state (health/pause/errors)
          // + card list/order + per-card structure. While it's unchanged we
          // patch nodes in place; a rebuild only happens when the layout (or
          // the strip) actually changes.
          const roster = JSON.stringify([
            machines.map(m=>[m.name, m.label, m.reachable, m.error, !!m.paused, !!m.local]),
            allBits.map(b=>[b.sid, b.canFocus, !!b.lastp])
          ]);
          const container = document.getElementById('machines');
          const mcluster = document.getElementById('mcluster');
          if(roster === cockpitRoster && mcluster && mcluster.children.length){
            for(const b of allBits){
              const card = container.querySelector(`.scard[data-sid="${b.sid}"]`);
              if(card) patchCard(card, b);
            }
          } else {
            // Machine cluster (right side of the instrument panel): dot + name
            // (+ ssh toggle for remotes). Green = reachable, dim gray = paused
            // (deliberate), red = enabled but unreachable (error in tooltip).
            // Rendered into its own #mcluster mount so it never collides with
            // the gauge bank that usageTick repaints on a separate cadence.
            let cluster = '';
            for(const m of machines){
              const dot = m.paused ? '#5a6472' : (m.reachable ? '#6f9e80' : '#b06e7c');
              const stateTip = m.paused ? 'tunnel paused'
                             : (m.reachable ? 'connected' : (m.error || 'unreachable'));
              // Mini toggle switch: knob left/dim = off, knob right/green = on.
              const tglInner = `<span class="tgl-ssh">ssh</span><span class="tgl-track"><span class="tgl-knob"></span></span>`;
              const tgl = m.local ? '' : (m.paused
                ? `<button class="tglbtn off" data-host="${escapeHtml(m.host||m.name)}" data-on="0" title="no ssh connection — click to connect">${tglInner}</button>`
                : `<button class="tglbtn live" data-host="${escapeHtml(m.host||m.name)}" data-on="1" title="ssh tunnel live — click to disconnect">${tglInner}</button>`);
              // Name wears the machine's stable hue (same one as its card
              // tags) so the mapping is learnable; the dot keeps health.
              const nameStyle = m.local ? '' :
                ` style="color:hsl(${machineHue(m.name)},65%,70%)"`;
              cluster += `<span class="ms${m.paused?' ms-paused':''}" title="${escapeHtml(m.label||'')} — ${escapeHtml(stateTip)}">
                <span class="msdot" style="background:${dot}"></span><span class="msname"${nameStyle}>${escapeHtml(m.name)}</span>${tgl}</span>`;
            }
            mcluster.innerHTML = cluster;
            container.innerHTML = (total
              ? '<div class="grid">' + allBits.map(cardHTML).join('') + '</div>'
              : '<div class="none">No sessions reporting yet.<br>Start a Claude session on any wired machine.</div>');
            wireCockpitCards();
            cockpitRoster = roster;
            appliedBits = {};
            for(const b of allBits) appliedBits[b.sid] = b;
          }
          const bits = [];
          if(need) bits.push(need+' need you');
          if(work) bits.push(work+' working');
          bits.push(total+' total');
          document.getElementById('cockpit-sub').textContent =
            bits.join(' · ') + ' · ' + new Date().toLocaleTimeString();
          document.title = (need ? `(${need}!) ` : '') + 'Ghostty Launcher';
        }

        // Click-outside = accept: while a card is editing, a mousedown anywhere
        // outside it commits the edit exactly like ✓. Registered on capture so
        // it runs before other handlers; the trailing click is swallowed via
        // justDragged so it can't double as a focus request on another card.
        let editingCard = null;
        function onDocMousedown(e){
          const card = editingCard;
          if(!card) return;
          if(e.target && e.target.closest && e.target.closest('.scard') === card) return;
          exitEdit(card);
          justDragged = true; setTimeout(()=>{ justDragged = false; }, 250);
        }

        function enterEdit(card){
          const pname = card.querySelector('.pname');
          const title = card.querySelector('.title');
          cpBusy = true; card.draggable = false; card.classList.add('editing');
          if(title){
            title.contentEditable = 'true';   // sublabel editable in edit mode
            // contenteditable often leaves a stray <br>/whitespace after the
            // user deletes text — normalize so :empty (placeholder) works.
            if(!title.textContent.trim()) title.innerHTML = '';
            // Remember initial values so exit only saves actual changes —
            // otherwise the fallback conversation title gets silently saved
            // as a custom label just by opening and closing edit mode.
            card.dataset.label0 = title.textContent.trim();
          }
          if(pname){
            pname.contentEditable = 'true';
            card.dataset.name0 = pname.textContent.trim();
            pname.focus();
            const r = document.createRange(); r.selectNodeContents(pname); r.collapse(false);
            const sel = getSelection(); sel.removeAllRanges(); sel.addRange(r);
          }
          editingCard = card;
          // The mousedown that produced the ✎/dblclick already happened, so
          // registering now can't self-trigger.
          document.addEventListener('mousedown', onDocMousedown, true);
        }
        function exitEdit(card){
          document.removeEventListener('mousedown', onDocMousedown, true);
          editingCard = null;
          const pname = card.querySelector('.pname');
          const title = card.querySelector('.title');
          if(pname){
            pname.contentEditable = 'false';
            const name = pname.textContent.trim();
            if(name !== card.dataset.name0)
              saveUI({identity: true, cwd: pname.dataset.cwd, name});
          }
          if(title){
            title.contentEditable = 'false';
            const label = title.textContent.trim();
            if(!label) title.innerHTML = '';   // shed stray <br> so :empty hides it
            if(label !== card.dataset.label0)
              saveUI({session_id: title.dataset.sid, label});
          }
          card.classList.remove('editing'); card.draggable = true; cpBusy = false;
        }

        function persistOrder(){
          const sids = [...document.querySelectorAll('.scard')].map(c=>c.dataset.sid);
          manualOrder = sids;
          saveUI({order: sids});
        }

        let dragEl = null;
        let justDragged = false;  // suppress the click that trails a drag-reorder

        // Raise the terminal window for a card. The server tries deterministic
        // joins first (the session's Ghostty ancestor pid / tty recorded by the
        // hook, then the cwd's launcher project window by exact --title), then
        // these candidate needles (stamped title, cwd basename, AI task
        // summary). For LOCAL sessions sid+cwd also let the server re-read the
        // freshest AI summary from the transcript at click time; remote
        // transcripts live on the VPS, so remote cards rely on the stored hint.
        function sendFocus(card){
          if(!card || !card.classList.contains('focusable')) return;
          const pname = card.querySelector('.pname');
          const isLocal = !!card.querySelector('.mtag-local');
          fetch('/api/focus?title=' + encodeURIComponent(card.dataset.ft || '')
                + '&alt=' + encodeURIComponent(card.dataset.fa || '')
                + '&hint=' + encodeURIComponent(card.dataset.fh || '')
                + '&sid=' + encodeURIComponent(card.dataset.sid || '')
                + '&cwd=' + encodeURIComponent((pname && pname.dataset.cwd) || '')
                + '&mach=' + encodeURIComponent(!isLocal ? (card.dataset.fm || '') : '')).catch(()=>{});
        }
        function wireCockpitCards(){
          // Sublabel note — editable only inside edit mode; Enter/Escape ends the
          // edit (and saves), consistent with the name field.
          document.querySelectorAll('.scard .title').forEach(el=>{
            el.addEventListener('keydown', e=>{
              if(e.key==='Enter' || e.key==='Escape'){ e.preventDefault(); exitEdit(el.closest('.scard')); }
            });
          });
          // Double-click the color header band to enter edit mode: name +
          // sublabel become editable + colorpicker appears. Ignore the inner
          // controls (swatch / ✕) so they keep their own behavior, and do
          // nothing if already editing (lets you select header text then).
          document.querySelectorAll('.scard .proj').forEach(proj=>{
            proj.addEventListener('dblclick', e=>{
              if(e.target.closest('.swatch, .xbtn')) return;
              const card = proj.closest('.scard');
              if(card.classList.contains('editing')) return;
              enterEdit(card);
            });
          });
          // Tunnel on/off chips on remote machines in the instrument panel.
          document.querySelectorAll('.cockpit-panel .tglbtn').forEach(btn=>{
            btn.addEventListener('click', async e=>{
              e.stopPropagation();
              const enable = btn.dataset.on !== '1';
              btn.disabled = true;
              try {
                await fetch('/api/tunnel', {method:'POST',
                  headers:{'Content-Type':'application/json'},
                  body: JSON.stringify({name: btn.dataset.host, enabled: enable})});
              } catch(err){}
              cockpitTick();   // re-render with the new paused state now
            });
          });
          // ✕ soft-dismisses the session from its collector; if the session is
          // alive its next hook event re-ingests it and the card respawns.
          document.querySelectorAll('.scard .xbtn').forEach(btn=>{
            btn.addEventListener('click', async e=>{
              e.stopPropagation();
              if(justDragged) return;
              const card = btn.closest('.scard');
              try {
                await fetch('/api/dismiss', {method:'POST',
                  headers:{'Content-Type':'application/json'},
                  body: JSON.stringify({sid: card.dataset.sid})});
              } catch(err){}
              cockpitTick();   // refresh now — don't wait for the next poll
            });
          });
          // Plain click anywhere on a focusable card's background also raises
          // its window. Guards: not in edit mode, not on interactive bits
          // (buttons / swatch / name / note), not the click that trails a
          // drag-reorder, and not a click where the mouse actually moved.
          document.querySelectorAll('.scard.focusable').forEach(card=>{
            card.addEventListener('mousedown', e=>{ card._mx = e.clientX; card._my = e.clientY; });
            card.addEventListener('click', e=>{
              if(justDragged || card.classList.contains('editing')) return;
              if(e.target.closest('.swatch, .pname, .title, button, input, label')) return;
              if(card._mx != null &&
                 (Math.abs(e.clientX - card._mx) > 5 || Math.abs(e.clientY - card._my) > 5)) return;
              sendFocus(card);
            });
          });
          document.querySelectorAll('.scard .pname').forEach(el=>{
            el.addEventListener('keydown', e=>{
              if(e.key==='Enter' || e.key==='Escape'){ e.preventDefault(); exitEdit(el.closest('.scard')); }
            });
          });
          document.querySelectorAll('.scard .swatchpick').forEach(inp=>{
            inp.addEventListener('input', ()=>{
              const v = inp.value, proj = inp.closest('.proj');
              // Header band is a flat solid fill of the session color; live-
              // preview it directly so the picker updates the band immediately.
              // Commit persists via saveUI (change) and later diff-patch polls
              // reapply the same solid fill from headStyle (background:<color>).
              if(proj) proj.style.background = v;
            });
            inp.addEventListener('change', ()=>{ saveUI({identity: true, cwd: inp.dataset.cwd, color: inp.value}); });
          });
          // Drag to reorder.
          document.querySelectorAll('.scard').forEach(card=>{
            card.addEventListener('dragstart', e=>{
              dragEl = card; cpBusy = true; card.classList.add('dragging');
              e.dataTransfer.effectAllowed = 'move';
            });
            card.addEventListener('dragend', ()=>{
              card.classList.remove('dragging');
              document.querySelectorAll('.scard.dragover').forEach(c=>c.classList.remove('dragover'));
              dragEl = null; cpBusy = false; persistOrder();
              // Swallow the click some browsers fire right after a drag so a
              // reorder never doubles as a focus request.
              justDragged = true; setTimeout(()=>{ justDragged = false; }, 250);
            });
            card.addEventListener('dragover', e=>{
              e.preventDefault();
              if(!dragEl || dragEl===card) return;
              const grid = card.parentElement;
              const rect = card.getBoundingClientRect();
              const after = (e.clientY - rect.top) / rect.height > 0.5;
              grid.insertBefore(dragEl, after ? card.nextSibling : card);
            });
          });
        }

        // ---- Account usage fuel gauges (Claude Code /usage) ----------------
        // Polls /api/usage every 60s, fully independent of the 1.5s roster
        // poll and its diff-renderer. Writes ONLY the #gauges mount inside the
        // instrument panel (never the sibling #mcluster the roster owns), and
        // collapses that mount entirely when usage is unavailable.
        // Gauges read as fuel tanks: the fill = quota REMAINING (100 − used),
        // anchored at the bottom and draining downward as quota is consumed —
        // a full bright column is untouched quota, a low bar is nearly out.
        let usageTimer = null;
        // Severity by REMAINING fuel, five bands: neon blue 100-80, green 80-40,
        // yellow 40-25, orange 25-10, red 10-0. A value exactly on a boundary
        // takes the better (higher) band — e.g. 80 → blue, 40 → green, 25 → yellow.
        function fuelSev(rem){
          return rem<10 ? 'g-crit'
               : rem<25 ? 'g-deep'
               : rem<40 ? 'g-warn'
               : rem<80 ? 'g-ok'
               : 'g-full';
        }
        // Compact local clock time, e.g. "9pm" / "9:42pm".
        function fuelClock(t){
          const d = new Date(t);
          let h = d.getHours(); const m = d.getMinutes();
          const ap = h >= 12 ? 'pm' : 'am';
          h = h % 12 || 12;
          return h + (m ? ':' + String(m).padStart(2,'0') : '') + ap;
        }
        // Reset caption always includes the local time of day: within 24h it
        // pairs the countdown with the clock ("3h · 9pm"), further out it
        // pairs the weekday with the clock ("Sun 9pm").
        function fuelReset(iso){
          if(!iso) return '';
          const t = new Date(iso).getTime();
          if(isNaN(t)) return '';
          const diff = t - Date.now();
          if(diff <= 0) return 'now';
          const clock = fuelClock(t);
          if(diff < 3600000) return Math.floor(diff/60000) + 'm · ' + clock;
          if(diff < 86400000) return Math.floor(diff/3600000) + 'h · ' + clock;
          return new Date(t).toLocaleDateString([], {weekday:'short'}) + ' ' + clock;
        }
        function fuelGauge(label, pctUsed, iso, extraCls){
          const used = Math.max(0, Math.min(100, Math.round(pctUsed)));
          const rem = 100 - used;                 // fuel left
          const sev = fuelSev(rem);
          const reset = fuelReset(iso);
          return `<div class="gauge ${sev}${extraCls ? ' ' + extraCls : ''}">`
            + `<div class="g-pct">${rem}%</div>`
            + `<div class="g-track"><i class="g-fill" style="height:${rem}%"></i></div>`
            + `<div class="g-lab">${escapeHtml(label)}</div>`
            + `<div class="g-reset">${reset ? escapeHtml(reset) : ''}</div>`
            + `</div>`;
        }
        async function usageTick(){
          let d;
          try { d = await (await fetch('/api/usage')).json(); }
          catch(e){ return; }  // keep last render on transient failure
          const el = document.getElementById('gauges');
          if(!el) return;
          if(!d || !d.available){ el.style.display='none'; el.innerHTML=''; return; }
          let html = '';
          if(d.session && d.session.pct!=null) html += fuelGauge('5H', d.session.pct, d.session.resets_at);
          if(d.weekly && d.weekly.pct!=null)   html += fuelGauge('WEEK', d.weekly.pct, d.weekly.resets_at);
          const models = (d.models||[]).filter(m=>m && m.pct!=null);
          models.forEach((m,i)=>{ html += fuelGauge(m.name||'', m.pct, m.resets_at, i===0 ? 'g-model-first' : ''); });
          if(!html.trim()){ el.style.display='none'; el.innerHTML=''; return; }
          el.innerHTML = html;
          el.style.display = 'flex';
        }

        // Independent request/mount: a Claude usage failure cannot hide Codex.
        async function codexUsageTick(){
          const el = document.getElementById('codex-gauges');
          if(!el) return;
          let d;
          try {
            const response = await fetch('/api/usage/codex');
            if(!response.ok) throw new Error('usage unavailable');
            d = await response.json();
          } catch(e){
            if(el.innerHTML){
              el.title = 'Codex usage could not refresh; showing last known allowance';
              el.querySelector('.g-reset').textContent = 'cached';
            }
            return;
          }
          if(!d.available || !d.weekly){ el.style.display='none'; el.innerHTML=''; return; }
          el.innerHTML = fuelGauge('CODEX WEEK', d.weekly.pct, d.weekly.resets_at);
          const remaining = 100 - Math.round(d.weekly.pct);
          el.title = `Codex weekly allowance: ${remaining}% remaining · ${Math.round(d.weekly.pct)}% used`
            + ` · Resets ${new Date(d.weekly.resets_at).toLocaleString()}`
            + (d.stale ? ' · Cached; refresh unavailable' : '');
          const track = el.querySelector('.g-track');
          track.setAttribute('role', 'meter');
          track.setAttribute('aria-label', 'Codex weekly allowance remaining');
          track.setAttribute('aria-valuemin', '0');
          track.setAttribute('aria-valuemax', '100');
          track.setAttribute('aria-valuenow', remaining);
          if(d.stale) el.querySelector('.g-reset').textContent = 'cached · ' + fuelReset(d.weekly.resets_at);
          el.style.display = 'flex';
        }

        function startCockpit(){
          if(!cockpitTimer){ cockpitTick(); cockpitTimer = setInterval(cockpitTick, 1500); }
          if(!usageTimer){
            const refreshUsage = ()=>{ usageTick(); codexUsageTick(); };
            refreshUsage(); usageTimer = setInterval(refreshUsage, 60000);
          }
        }

        // Bulk-dismiss every stale card (same soft semantics as ✕: live
        // sessions respawn on their next hook event).
        document.getElementById('close-stale').addEventListener('click', async ()=>{
          if(!staleSids.length) return;
          try {
            await fetch('/api/dismiss', {method:'POST',
              headers:{'Content-Type':'application/json'},
              body: JSON.stringify({sids: staleSids})});
          } catch(e){}
          cockpitTick();   // cards vanish at once, no waiting for the poll
        });

        // Cockpit is the default view; launcher data preloads in the background.
        renderCards();
        loadProjects();
        startCockpit();
    </script>
</body>
</html>
"""


# Standalone per-project info window (opened from a launcher card's ℹ button as
# its own browser window). Self-contained: reads ?name= from the URL and pulls
# the AI briefing (where-we-are + your-work-vs-others), the git timeline, and
# the project's launch config from the existing /api endpoints. Includes its own
# "Launch terminal" button so the window is a one-stop project cockpit.
PROJECT_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Project Info</title>
    <link rel="icon" href="/favicon.ico" sizes="any">
    __BG_ROTATE_JS__
    <style>
        __BG_VARIANT_CSS__
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            min-height: 100vh; color: #e2e8f0; padding: 1.75rem 2rem 3rem;
            /* Shares the launcher's rotating palette (see BG_VARIANT_CSS). */
            background:
                radial-gradient(1050px 600px at 8% -8%, var(--bg-p1), transparent 60%),
                radial-gradient(1150px 660px at 96% -4%, var(--bg-p2), transparent 60%),
                radial-gradient(820px 640px at 16% 44%, var(--bg-p3), transparent 62%),
                radial-gradient(860px 680px at 90% 60%, var(--bg-p4), transparent 62%),
                radial-gradient(1000px 760px at 82% 116%, var(--bg-p5), transparent 58%),
                var(--bg-base);
            background-attachment: fixed;
        }
        /* Perspective grid + scanlines, matching the cockpit. */
        body::before {
            content:''; position:fixed; left:0; right:0; bottom:0; height:42vh; z-index:-2;
            pointer-events:none;
            background-image:
                linear-gradient(var(--bg-grid-h) 1px, transparent 1px),
                linear-gradient(90deg, var(--bg-grid-v) 1px, transparent 1px);
            background-size: 100% 34px, 3.2vw 100%;
            transform: perspective(320px) rotateX(64deg);
            transform-origin: bottom center;
            mask-image: linear-gradient(to top, #000 0%, rgba(0,0,0,.5) 45%, transparent 100%);
            -webkit-mask-image: linear-gradient(to top, #000 0%, rgba(0,0,0,.5) 45%, transparent 100%);
            opacity:.5;
        }
        body::after {
            content:''; position:fixed; inset:0; z-index:-1; pointer-events:none;
            background: repeating-linear-gradient(to bottom,
                rgba(255,255,255,.014) 0 1px, transparent 1px 3px);
        }
        a { color: #7dd3fc; }
        .wrap { max-width: 860px; margin: 0 auto; }

        .phead { display: flex; align-items: center; gap: 1rem; margin-bottom: 1.5rem; }
        .phead .picon {
            width: 62px; height: 62px; border-radius: 16px; flex: 0 0 auto;
            display: flex; align-items: center; justify-content: center;
            font-size: 2rem; box-shadow: 0 6px 22px rgba(0,0,0,.45);
        }
        .phead .pname { font-size: 1.6rem; font-weight: 700; line-height: 1.1; }
        .phead .ppath {
            font-size: 0.78rem; color: #94a3b8; margin-top: 0.25rem;
            font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
            word-break: break-all;
        }
        .phead .spacer { flex: 1; }
        .btn {
            padding: 0.6rem 1.15rem; border: none; border-radius: 9px;
            cursor: pointer; font-size: 0.9rem; font-weight: 600;
            transition: all 0.18s; white-space: nowrap;
        }
        .btn-launch {
            background: linear-gradient(135deg,#ff2d95,#8b5cf6); color: #fff;
            box-shadow: 0 0 18px -4px rgba(255,45,149,.6);
        }
        .btn-launch:hover { filter: brightness(1.1); transform: translateY(-1px); }
        .btn-ghost {
            background: rgba(255,255,255,0.08); color: #cbd5e1;
        }
        .btn-ghost:hover { background: rgba(255,255,255,0.16); color: #fff; }
        .btn-ghost.spinning { opacity: 0.55; pointer-events: none; }

        .section { margin-bottom: 1.75rem; }
        .section > h2 {
            font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.08em;
            color: #7c89a3; margin-bottom: 0.7rem; display: flex; align-items: center; gap: 0.5rem;
        }
        .panel {
            background: rgba(255,255,255,0.04);
            border: 1px solid rgba(255,255,255,0.08);
            border-radius: 14px; padding: 1.25rem 1.4rem;
        }
        .prose { font-size: 0.95rem; line-height: 1.62; color: #d7deea; }
        .prose p { margin: 0 0 0.5rem 0; }
        .prose p:last-child { margin-bottom: 0; }
        .prose ul { margin: 0.2rem 0 0.4rem 1.1rem; }
        .prose li { margin: 0.2rem 0; color: #c2ccdb; }
        .prose strong { color: #f1f5f9; }
        .prose code {
            background: rgba(0,0,0,0.4); padding: 0.08rem 0.34rem; border-radius: 5px;
            font-size: 0.85em; font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
            color: #a5f3fc;
        }
        .muted { color: #64748b; font-style: italic; }

        /* Your work vs others — two columns on wide screens */
        .split { display: grid; grid-template-columns: 1fr 1fr; gap: 1rem; }
        @media (max-width: 680px) { .split { grid-template-columns: 1fr; } }
        .split .panel h3 {
            font-size: 0.82rem; font-weight: 700; margin-bottom: 0.55rem;
            display: flex; align-items: center; gap: 0.4rem;
        }
        .split .mine h3 { color: #f0abfc; }
        .split .theirs h3 { color: #7dd3fc; }
        .split .mine { border-color: rgba(240,171,252,0.22); }

        .meta-line {
            font-size: 0.75rem; color: #64748b; margin-top: 0.6rem;
            display: flex; gap: 0.75rem; flex-wrap: wrap; align-items: center;
        }
        .pill {
            background: rgba(255,255,255,0.06); border-radius: 999px;
            padding: 0.15rem 0.6rem; font-size: 0.72rem; color: #94a3b8;
        }

        /* Timeline */
        .commit {
            border-left: 2px solid rgba(255,255,255,0.1);
            padding: 0.55rem 0 0.55rem 0.9rem; margin-left: 0.4rem;
        }
        .commit.mine { border-left-color: #d946ef; }
        .commit .c-top {
            display: flex; gap: 0.6rem; align-items: baseline; flex-wrap: wrap;
            font-size: 0.76rem; color: #8b98ad;
        }
        .commit .c-sha {
            font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
            color: #a5b4fc;
        }
        .commit .c-author { color: #94a3b8; }
        .commit .c-author.me { color: #e879f9; font-weight: 600; }
        .commit .c-stat .add { color: #4ade80; }
        .commit .c-stat .del { color: #f87171; }
        .commit .c-subject { font-size: 0.92rem; color: #e2e8f0; margin-top: 0.15rem; }
        .commit .c-body {
            font-size: 0.8rem; color: #94a3b8; white-space: pre-wrap;
            margin-top: 0.25rem; max-height: 8rem; overflow: auto;
        }
        .loadmore { margin: 1rem 0 0; }
        .empty { color: #64748b; padding: 1rem 0; }
        .load-spin::after {
            content: '…'; animation: dots 1.2s steps(4,end) infinite;
        }
        @keyframes dots { 0%{opacity:.3;} 50%{opacity:1;} 100%{opacity:.3;} }
    </style>
</head>
<body>
    <div class="wrap">
        <div class="phead">
            <div class="picon" id="picon">📁</div>
            <div>
                <div class="pname" id="pname">Loading…</div>
                <div class="ppath" id="ppath"></div>
            </div>
            <div class="spacer"></div>
            <button class="btn btn-launch" id="launch-btn" onclick="launchTerminal()">🖥 Launch terminal</button>
        </div>

        <div class="section">
            <h2>📍 Where we are
                <span class="spacer" style="flex:1"></span>
                <button class="btn btn-ghost" id="regen-btn" style="font-size:0.72rem;padding:0.3rem 0.7rem"
                        onclick="loadBriefing(true)">↻ Regenerate</button>
            </h2>
            <div class="panel prose" id="where"><span class="load-spin">Generating briefing</span></div>
            <div class="meta-line" id="brief-meta"></div>
        </div>

        <div class="section" id="split-section" style="display:none">
            <h2>👥 Who's been doing what</h2>
            <div class="split">
                <div class="panel mine">
                    <h3>✍️ Your recent work</h3>
                    <div class="prose" id="your-work"></div>
                </div>
                <div class="panel theirs">
                    <h3>🤝 Others' recent work</h3>
                    <div class="prose" id="others-work"></div>
                </div>
            </div>
        </div>

        <div class="section">
            <h2>🕑 Git timeline</h2>
            <div id="timeline"><div class="empty load-spin">Loading commits</div></div>
        </div>
    </div>

    <script>
        const params = new URLSearchParams(location.search);
        const PROJECT = params.get('name') || '';
        let project = null;   // launch config for this project
        let sbSkip = 0;
        let myName = '';      // 'me' identity from the briefing, for timeline highlight

        function escapeHtml(str) {
            return String(str == null ? '' : str)
                .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
        }
        function mdInline(s) {
            s = escapeHtml(s);
            s = s.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
            s = s.replace(/`([^`]+)`/g, '<code>$1</code>');
            return s;
        }
        // bullets + paragraphs + inline bold/code (matches the main app renderer)
        function renderMd(text) {
            const lines = (text || '').replace(/\r/g, '').split('\n');
            let html = '', inList = false;
            for (const raw of lines) {
                const line = raw.trim();
                const bullet = /^[-*•]\s+(.*)/.exec(line);
                if (bullet) {
                    if (!inList) { html += '<ul>'; inList = true; }
                    html += '<li>' + mdInline(bullet[1]) + '</li>';
                } else {
                    if (inList) { html += '</ul>'; inList = false; }
                    if (line) html += '<p>' + mdInline(line) + '</p>';
                }
            }
            if (inList) html += '</ul>';
            return html || ('<p>' + escapeHtml(text) + '</p>');
        }
        function rel(epoch) {
            if (!epoch) return '';
            const s = Date.now() / 1000 - epoch;
            if (s < 60) return 'just now';
            if (s < 3600) return Math.floor(s/60) + 'm ago';
            if (s < 86400) return Math.floor(s/3600) + 'h ago';
            if (s < 604800) return Math.floor(s/86400) + 'd ago';
            if (s < 2592000) return Math.floor(s/604800) + 'w ago';
            if (s < 31536000) return Math.floor(s/2592000) + 'mo ago';
            return Math.floor(s/31536000) + 'y ago';
        }

        async function loadProject() {
            document.title = PROJECT ? PROJECT + ' · Info' : 'Project Info';
            if (!PROJECT) {
                document.getElementById('pname').textContent = 'No project specified';
                return;
            }
            try {
                const res = await fetch('/api/projects');
                const list = await res.json();
                project = (list || []).find(p => p.name === PROJECT) || null;
            } catch (e) { project = null; }
            document.getElementById('pname').textContent = PROJECT;
            const icon = document.getElementById('picon');
            if (project) {
                icon.textContent = project.icon || '📁';
                icon.style.background = project.background || '#16213e';
                icon.style.color = project.foreground || '#fff';
                document.getElementById('ppath').textContent =
                    project.ssh ? 'ssh: ' + project.ssh : (project.directory || '');
            } else {
                document.getElementById('launch-btn').style.display = 'none';
            }
        }

        async function launchTerminal() {
            if (!project) return;
            const btn = document.getElementById('launch-btn');
            const old = btn.textContent;
            btn.textContent = '🖥 Launching…';
            try {
                await fetch('/api/launch', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ name: project.name })
                });
                btn.textContent = '✓ Launched';
            } catch (e) {
                btn.textContent = '✕ Failed';
            }
            setTimeout(() => { btn.textContent = old; }, 1800);
        }

        async function loadBriefing(refresh) {
            const where = document.getElementById('where');
            const regen = document.getElementById('regen-btn');
            if (refresh) regen.classList.add('spinning');
            where.innerHTML = '<span class="load-spin">Generating briefing</span>';
            document.getElementById('brief-meta').innerHTML = '';
            let b = null;
            try {
                const res = await fetch('/api/storybook/briefing?project=' +
                    encodeURIComponent(PROJECT) + (refresh ? '&refresh=1' : ''));
                b = await res.json();
            } catch (e) { b = null; }
            regen.classList.remove('spinning');
            if (!b) { where.innerHTML = '<span class="muted">Briefing unavailable.</span>'; return; }
            myName = b.me || '';
            if (b.summary) {
                where.innerHTML = renderMd(b.summary);
            } else {
                const why = ({
                    'no-api-key': 'No Anthropic API key in the keychain (service “cockpit-anthropic”).',
                    'no-history': 'This repository has no commit history or PROJECT_STATE.md yet.',
                    'unknown-project': 'This project is not in the launcher config.'
                })[b.error] || ('Briefing unavailable (' + (b.error || 'unknown') + ').');
                where.innerHTML = '<span class="muted">' + escapeHtml(why) + '</span>';
            }
            // meta pills
            const meta = document.getElementById('brief-meta');
            const pills = [];
            if (b.contributors && b.contributors.length)
                pills.push(b.contributors.length + ' contributor' +
                           (b.contributors.length > 1 ? 's' : ''));
            if (typeof b.commit_count === 'number')
                pills.push(b.commit_count + ' recent commits');
            if (b.has_state) pills.push('PROJECT_STATE.md');
            if (b.cached) pills.push('cached');
            else if (b.generated_at_epoch) pills.push('freshly generated');
            meta.innerHTML = pills.map(p => '<span class="pill">' + escapeHtml(p) + '</span>').join('');

            // me vs others split (multi-contributor repos only)
            const split = document.getElementById('split-section');
            if (b.is_multi && (b.your_work || b.others_work)) {
                split.style.display = '';
                document.getElementById('your-work').innerHTML = b.your_work
                    ? renderMd(b.your_work) : '<span class="muted">No recent commits from you.</span>';
                document.getElementById('others-work').innerHTML = b.others_work
                    ? renderMd(b.others_work) : '<span class="muted">No recent commits from others.</span>';
            } else {
                split.style.display = 'none';
            }
        }

        function commitHtml(c) {
            const isMe = myName && c.author_name &&
                c.author_name.toLowerCase() === myName.toLowerCase();
            const body = c.body ? '<div class="c-body">' + escapeHtml(c.body) + '</div>' : '';
            return '<div class="commit' + (isMe ? ' mine' : '') + '">' +
                '<div class="c-top">' +
                    '<span class="c-sha">' + escapeHtml(c.short_sha) + '</span>' +
                    '<span>' + escapeHtml(c.author_relative) + '</span>' +
                    '<span class="c-stat"><span class="add">+' + c.insertions + '</span> ' +
                        '<span class="del">−' + c.deletions + '</span> ' + c.files_changed + 'f</span>' +
                    '<span class="c-author' + (isMe ? ' me' : '') + '">' +
                        escapeHtml(c.author_name) + (isMe ? ' (you)' : '') + '</span>' +
                '</div>' +
                '<div class="c-subject">' + escapeHtml(c.subject) + '</div>' + body +
            '</div>';
        }

        async function loadTimeline(append) {
            const tl = document.getElementById('timeline');
            let commits = [];
            try {
                const res = await fetch('/api/storybook?project=' +
                    encodeURIComponent(PROJECT) + '&skip=' + sbSkip);
                commits = await res.json();
            } catch (e) { commits = []; }
            if (!append && (!commits || !commits.length)) {
                tl.innerHTML = '<div class="empty">No commit history for this project.</div>';
                return;
            }
            const html = (commits || []).map(commitHtml).join('');
            const more = (commits && commits.length >= 100)
                ? '<button class="btn btn-ghost loadmore" onclick="loadOlder()">Load older ↓</button>' : '';
            if (append) {
                const btn = tl.querySelector('.loadmore');
                if (btn) btn.remove();
                tl.insertAdjacentHTML('beforeend', html + more);
            } else {
                tl.innerHTML = html + more;
            }
        }
        function loadOlder() { sbSkip += 100; loadTimeline(true); }

        (async function init() {
            await loadProject();
            // Briefing carries the 'me' identity used to highlight the timeline,
            // so run it first, then paint the timeline.
            await loadBriefing(false);
            await loadTimeline(false);
        })();
    </script>
</body>
</html>
"""


# Inject the shared rotating-palette CSS + head script into both pages so the
# launcher and the info windows always cycle through the same set in lockstep.
def _inject_bg(tpl):
    return (tpl.replace("__BG_VARIANT_CSS__", BG_VARIANT_CSS)
               .replace("__BG_ROTATE_JS__", BG_ROTATE_JS)
               .replace("__ICON_V__", ICON_VERSION))


HTML_TEMPLATE = _inject_bg(HTML_TEMPLATE)
PROJECT_HTML_TEMPLATE = _inject_bg(PROJECT_HTML_TEMPLATE)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # Suppress request logging

    def _send_response(self, content, content_type="text/html", status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if isinstance(content, bytes):
            data = content
        else:
            data = content.encode('utf-8')
        self.send_header("Content-Length", len(data))
        self.end_headers()
        self.wfile.write(data)

    def _send_asset(self, filename, content_type):
        """Serve a static file from ASSETS_DIR (PWA icons)."""
        path = os.path.join(ASSETS_DIR, filename)
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            self._send_response("Not Found", status=404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", len(data))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        # Bare path without query string, so "/?anything" still serves root.
        route = urlparse(self.path).path
        if route == "/" or route == "/index.html":
            self._send_response(HTML_TEMPLATE)
        elif route == "/project":
            # Standalone per-project info window. Static HTML; it reads ?name=
            # client-side and pulls data from the /api/* endpoints.
            self._send_response(PROJECT_HTML_TEMPLATE)
        elif route == "/manifest.webmanifest":
            self._send_response(json.dumps(WEB_MANIFEST),
                                "application/manifest+json")
        elif route == "/icon-192.png":
            self._send_asset("icon-192.png", "image/png")
        elif route == "/icon-512.png":
            self._send_asset("icon-512.png", "image/png")
        elif route == "/apple-touch-icon.png":
            self._send_asset("apple-touch-icon.png", "image/png")
        elif route == "/favicon.ico" or route == "/favicon.png":
            self._send_asset("favicon.png", "image/png")
        elif self.path == "/api/projects":
            self._send_response(json.dumps(load_config()), "application/json")
        elif self.path == "/api/status":
            self._send_response(json.dumps(load_status()), "application/json")
        elif self.path == "/api/live":
            self._send_response(json.dumps(cockpit_live()), "application/json")
        elif route == "/api/mini/sessions":
            self._send_response(json.dumps(mini_sessions()), "application/json")
        elif self.path == "/api/usage":
            self._send_response(json.dumps(account_usage()), "application/json")
        elif self.path == "/api/usage/codex":
            self._send_response(json.dumps(codex_usage.account_usage()), "application/json")
        elif self.path.startswith("/api/focus"):
            q = parse_qs(urlparse(self.path).query)
            self._send_response(json.dumps(focus_window(q.get("title", [""])[0],
                                                        q.get("alt", [""])[0],
                                                        q.get("hint", [""])[0],
                                                        q.get("sid", [""])[0],
                                                        q.get("cwd", [""])[0],
                                                        q.get("mach", [""])[0])),
                                "application/json")
        elif route == "/api/storybook/overview":
            self._send_response(json.dumps(storybook.repo_overview()),
                                "application/json")
        elif route == "/api/storybook/summary":
            q = parse_qs(urlparse(self.path).query)
            name = q.get("project", [""])[0]
            sha = q.get("sha", [""])[0]
            self._send_response(json.dumps(storybook.commit_summary(name, sha)),
                                "application/json")
        elif route == "/api/storybook/briefing":
            q = parse_qs(urlparse(self.path).query)
            name = q.get("project", [""])[0]
            refresh = q.get("refresh", ["0"])[0] in ("1", "true", "yes")
            self._send_response(
                json.dumps(storybook.project_briefing(name, refresh=refresh)),
                "application/json")
        elif route == "/api/storybook":
            q = parse_qs(urlparse(self.path).query)
            name = q.get("project", [""])[0]
            skip = q.get("skip", ["0"])[0]
            self._send_response(json.dumps(storybook.commit_timeline(name, skip=skip)),
                                "application/json")
        elif self.path.startswith("/api/history"):
            q = parse_qs(urlparse(self.path).query)
            self._send_response(json.dumps(load_history(q.get("project", [""])[0])),
                                "application/json")
        else:
            self._send_response("Not Found", status=404)

    def do_POST(self):
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length).decode()

        if self.path == "/api/projects":
            projects = json.loads(body)
            save_config(projects)
            self._send_response('{"ok":true}', "application/json")

        elif self.path == "/api/launch" and "name" in json.loads(body or "{}"):
            # Launcher cards send {name, host?}; the server resolves where and
            # how (laptop dir / mini mosh+tmux / generic ssh) from the config.
            # An existing window for that project+host is focused instead of
            # opening a duplicate; {force: true} (⌥-click) always opens one.
            data = json.loads(body)
            p = find_project(data.get("name"))
            try:
                if not p:
                    raise ValueError(f"no project named {data.get('name')!r}")
                res = focus_or_launch(p, data.get("host") or None,
                                      force=bool(data.get("force")))
                self._send_response(json.dumps(res), "application/json")
            except ValueError as e:
                self._send_response(json.dumps({"ok": False, "error": str(e)}),
                                    "application/json", status=400)

        elif self.path in ("/api/vpn/euvtech/connect", "/api/vpn/euvtech/disconnect",
                           "/api/vpn/cxro/restart"):
            fn = {"/api/vpn/euvtech/connect": vpn_euvtech_connect,
                  "/api/vpn/euvtech/disconnect": vpn_euvtech_disconnect,
                  "/api/vpn/cxro/restart": vpn_cxro_restart}[self.path]
            res = fn()
            self._send_response(json.dumps(res), "application/json",
                                status=200 if res.get("ok") else 409)

        elif self.path == "/api/move":
            data = json.loads(body or "{}")
            res = move_project(data.get("name", ""), data.get("to", ""),
                               dry_run=bool(data.get("dry_run", True)),
                               skip_memory_sync=bool(data.get("skip_memory_sync")))
            self._send_response(json.dumps(res), "application/json")

        elif self.path == "/api/sync":
            data = json.loads(body or "{}")
            res = sync_project(data.get("name", ""), data.get("direction", ""),
                               include_uncommitted=bool(data.get("include_uncommitted")),
                               dry_run=bool(data.get("dry_run", True)))
            self._send_response(json.dumps(res), "application/json")

        elif self.path == "/api/launch":
            data = json.loads(body)
            success = launch_ghostty(
                data.get("directory", "~"),
                data["background"],
                data.get("foreground", "#ffffff"),
                data.get("ssh"),
                data.get("title"),
                data.get("command"),
                bool(data.get("tmux")),
                data.get("transport") or "ssh",
                data.get("mosh_server")
            )
            self._send_response(json.dumps({"ok": success}), "application/json")

        elif self.path == "/api/ui":
            ui = update_cockpit_ui(json.loads(body))
            self._send_response(json.dumps(ui), "application/json")

        elif self.path == "/api/dismiss":
            # Accepts {sid} for one session or {sids: [...]} for a bulk
            # dismiss (e.g. the "close stale" action). Same soft semantics:
            # live sessions respawn on their next hook event.
            data = json.loads(body or "{}")
            sids = data.get("sids")
            if not isinstance(sids, list):
                sids = [data.get("sid", "")]
            results = [dismiss_session(s) for s in sids if isinstance(s, str) and s]
            ok = bool(results) and all(r.get("ok") for r in results)
            self._send_response(json.dumps({"ok": ok, "count": len(results)}),
                                "application/json")

        elif self.path == "/api/tunnel":
            data = json.loads(body or "{}")
            self._send_response(
                json.dumps(set_tunnel_enabled(data.get("name", ""),
                                              bool(data.get("enabled", True)))),
                "application/json")

        else:
            self._send_response("Not Found", status=404)


def main():
    # Bind first: a second copy (e.g. launchd's KeepAlive respawn while
    # another instance holds the port) must fail before it touches anything.
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    # Port-forward ssh children of a previous launcher that died uncleanly.
    subprocess.run(["pkill", "-f", f"LocalCommand={PF_TAG}"], capture_output=True)
    start_cockpit_tunnels()
    start_mini_poller()
    url = f"http://127.0.0.1:{PORT}"
    print(f"Ghostty Launcher running at {url}")
    if "--no-browser" not in sys.argv:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.shutdown()


if __name__ == "__main__":
    main()
