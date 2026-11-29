#!/usr/bin/env python3
"""
Agent status emitter — Claude Code hook, identical on every machine.

Reads the hook JSON on stdin, maps the event to a coarse session state, enriches
it with lightweight signals (what Claude last said, how many subagents are live,
the pending permission), and fire-and-forgets it to the local collector
(127.0.0.1:8458). It ALWAYS exits 0 and never blocks Claude: the POST has a hard
0.5s timeout and every step is defensive.

Wire to: SessionStart, UserPromptSubmit, PreToolUse, PostToolUse, Notification,
Stop, SubagentStop, SessionEnd (see the settings.json snippet / install script).
"""

import json
import os
import re
import subprocess
import sys
import urllib.request

PORT = os.environ.get("AGENT_COLLECTOR_PORT", "8458")
URL = f"http://127.0.0.1:{PORT}/ingest"

# hook_event_name -> session state
EVENT_STATE = {
    "SessionStart": "starting",
    "UserPromptSubmit": "working",
    "PreToolUse": "working",
    "PostToolUse": "working",
    "Notification": "needs_input",  # blocked: permission or idle-wait
    "Stop": "done",                 # finished its turn — your move
    "SubagentStop": "working",      # a subagent finished; main agent continues
    "SessionEnd": "ended",
}

SUBAGENT_TOOLS = {"Task", "Agent"}

# System-injected "prompts" (UserPromptSubmit fires for these too) — never show
# them as the conversation title / last prompt.
NON_HUMAN_PROMPTS = (
    "<task-notification>",
    "[SYSTEM NOTIFICATION",
    "<local-command-caveat>",
    "<command-name>",
    "Caveat:",
)


def tool_detail(tool_name, tool_input):
    """'Bash: npm test' — tool name plus a concise target pulled from its args.
    Fully defensive: tool_input may be missing or any shape; never raises."""
    name = tool_name or ""
    target = ""
    try:
        ti = tool_input if isinstance(tool_input, dict) else {}
        if name == "Bash":
            target = " ".join(str(ti.get("command") or "").split())
        elif name in ("Edit", "Write", "Read", "NotebookEdit"):
            fp = str(ti.get("file_path") or "")
            target = os.path.basename(fp.rstrip("/")) if fp else ""
        elif name in ("Grep", "Glob"):
            target = str(ti.get("pattern") or "")
        elif name in ("Task", "Agent"):
            target = str(ti.get("description") or "")
        elif name == "WebFetch":
            target = str(ti.get("url") or "")
        elif name == "WebSearch":
            target = str(ti.get("query") or "")
    except Exception:
        target = ""
    detail = f"{name}: {target}" if target else name
    return detail[:80]


def project_name(cwd):
    if not cwd:
        return "?"
    return os.path.basename(cwd.rstrip("/")) or cwd


def _sub_path(sid):
    safe = re.sub(r"[^A-Za-z0-9_-]", "", sid or "")[:64]
    return f"/tmp/agent-sub-{safe}.cnt" if safe else None


def subagent_count(sid, delta=0, reset=False):
    """Track live subagents with a tiny per-session counter file. Approximate,
    but spawn/finish for one agent are serialized so it stays sane."""
    p = _sub_path(sid)
    if not p:
        return 0
    if reset:
        try:
            os.remove(p)
        except OSError:
            pass
        return 0
    n = 0
    try:
        with open(p) as f:
            n = int(f.read() or 0)
    except (IOError, ValueError):
        n = 0
    if delta:
        n = max(0, n + delta)
        try:
            with open(p, "w") as f:
                f.write(str(n))
        except IOError:
            pass
    return n


# ---- Process identity: which window is this session in? ---------------------
# The hook runs as a child of the Claude process; walking up the parent chain
# finds Claude (command `claude`, or a bare version string like `2.1.332` for
# the native build) and — on the Mac — the Ghostty process that owns the window
# (Ghostty runs one process per window). The dashboard focuses that pid
# directly instead of guessing by window title. One `ps` call, cached per
# session in /tmp and recomputed on SessionStart / UserPromptSubmit or when the
# cached Claude pid has died.
CLAUDE_COMM_RE = re.compile(r"^(claude|\d+\.\d+\.\d+)$")
GHOSTTY_COMM_RE = re.compile(r"^ghostty$", re.I)
PROC_KEYS = ("claude_pid", "ghostty_pid", "tty")


def _proc_cache_path(sid):
    safe = re.sub(r"[^A-Za-z0-9_-]", "", sid or "")[:64]
    return f"/tmp/agent-proc-{safe}.json" if safe else None


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except Exception:
        return False


def _ps_row(pid):
    """(ppid, tty, comm) for one pid via `ps -p` (~4 ms; a full `ps -A` with
    tty costs ~100 ms on a busy Mac). Works on macOS and Linux."""
    try:
        out = subprocess.run(["ps", "-o", "ppid=,tty=,comm=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=1).stdout.strip()
        ppid, tty, comm = out.split(None, 2)
        return int(ppid), tty, comm.strip()
    except Exception:
        return None


def find_process_identity(start_pid=None, ps_text=None):
    """{claude_pid, ghostty_pid, tty} from the hook's ancestry (0/"" when not
    found). `ps_text` (a `ps -A -o pid=,ppid=,tty=,comm=` listing) is for tests;
    normally each ancestor is looked up with its own small `ps -p` call."""
    info = {"claude_pid": 0, "ghostty_pid": 0, "tty": ""}
    table = None
    if ps_text is not None:
        table = {}
        for line in ps_text.splitlines():
            parts = line.split(None, 3)
            if len(parts) < 4:
                continue
            try:
                table[int(parts[0])] = (int(parts[1]), parts[2], parts[3].strip())
            except ValueError:
                continue
    pid = start_pid if start_pid is not None else os.getppid()
    seen = set()
    for _ in range(16):
        if not pid or pid <= 1 or pid in seen:
            break
        seen.add(pid)
        row = table.get(pid) if table is not None else _ps_row(pid)
        if not row:
            break
        ppid, tty, comm = row
        base = os.path.basename(comm.rstrip("/"))
        if not info["claude_pid"] and CLAUDE_COMM_RE.match(base):
            info["claude_pid"] = pid
            info["tty"] = "" if tty in ("??", "?", "-") else tty
        if GHOSTTY_COMM_RE.match(base):
            info["ghostty_pid"] = pid
            break
        pid = ppid
    return info


def process_identity(sid, event):
    path = _proc_cache_path(sid)
    if path and event not in ("SessionStart", "UserPromptSubmit"):
        try:
            with open(path) as f:
                cached = json.load(f)
            if cached.get("claude_pid") and _pid_alive(cached["claude_pid"]):
                return {k: cached.get(k) for k in PROC_KEYS}
        except Exception:
            pass
    info = find_process_identity()
    if path:
        try:
            with open(path, "w") as f:
                json.dump(info, f)
        except OSError:
            pass
    return info


def read_transcript(path):
    """Tail the transcript (cheap — only the final chunk) and pull orientation
    signals: what Claude last said, the context size + model from the latest
    `usage` block. The hook payload has none of this, but the transcript does."""
    info = {"activity": "", "context_tokens": 0, "model": "", "title_hint": ""}
    if not path or not os.path.exists(path):
        return info
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 131072))
            tail = f.read().decode("utf-8", "replace")
    except Exception:
        return info
    for line in tail.splitlines():
        try:
            obj = json.loads(line)
        except Exception:
            continue
        # Claude Code's AI task summary — the exact text it retitles the
        # terminal window with (minus the spinner glyph). Latest one wins;
        # it's our best focus-match needle for windows without stamped titles.
        if obj.get("type") == "ai-title":
            if obj.get("aiTitle"):
                info["title_hint"] = " ".join(str(obj["aiTitle"]).split())[:120]
            continue
        if obj.get("type") != "assistant":
            continue
        msg = obj.get("message", {})
        for block in msg.get("content", []):
            if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                info["activity"] = block["text"]
        u = msg.get("usage")
        if u:
            info["context_tokens"] = (u.get("input_tokens", 0)
                                      + u.get("cache_creation_input_tokens", 0)
                                      + u.get("cache_read_input_tokens", 0))
        if msg.get("model"):
            info["model"] = msg["model"]
    info["activity"] = " ".join(info["activity"].split())[:280]
    return info


def main():
    try:
        hook = json.load(sys.stdin)
    except Exception:
        return

    event = hook.get("hook_event_name", "")
    state = EVENT_STATE.get(event)
    if state is None:
        return

    sid = hook.get("session_id", "")
    cwd = hook.get("cwd") or os.getcwd()

    # Maintain the live subagent count.
    if event == "PreToolUse" and hook.get("tool_name") in SUBAGENT_TOOLS:
        subs = subagent_count(sid, +1)
    elif event == "SubagentStop":
        subs = subagent_count(sid, -1)
    elif event == "SessionEnd":
        subagent_count(sid, reset=True)
        subs = 0
    else:
        subs = subagent_count(sid)

    payload = {
        "session_id": sid,
        "event": event,
        "state": state,
        "cwd": cwd,
        "project": project_name(cwd),
        "subagents": subs,
    }

    if event == "Notification":
        payload["detail"] = (hook.get("message") or "")[:120]
    elif event in ("PreToolUse", "PostToolUse"):
        payload["detail"] = tool_detail(hook.get("tool_name", ""),
                                        hook.get("tool_input"))
    elif event == "UserPromptSubmit":
        prompt = " ".join((hook.get("prompt") or "").split())
        # UserPromptSubmit also fires for system-injected turns (task
        # notifications, command caveats). Don't let those clobber the card's
        # title/last_prompt — keep the previously stored real human prompt.
        if not prompt.startswith(NON_HUMAN_PROMPTS):
            payload["title"] = prompt[:90]        # first-wins: stable conversation name
            payload["last_prompt"] = prompt[:220]  # latest-wins: what you just asked

    # What Claude last said + context size/model — richest orientation signals.
    # Skip on the highest frequency event (PreToolUse) to keep tool calls snappy.
    # SessionStart is included so the badge refreshes right after a /compact
    # (Claude Code fires SessionStart with source:"compact" once compaction ends).
    if event in ("SessionStart", "PostToolUse", "Stop", "Notification", "SubagentStop"):
        info = read_transcript(hook.get("transcript_path"))
        if info["activity"]:
            payload["activity"] = info["activity"]
        if info["context_tokens"]:
            payload["context_tokens"] = info["context_tokens"]
        if info["model"]:
            payload["model"] = info["model"]
        if info["title_hint"]:
            payload["title_hint"] = info["title_hint"]

    # Permission mode (default / plan / acceptEdits / bypassPermissions) —
    # present on most hook events; the cockpit badges non-default modes.
    if hook.get("permission_mode"):
        payload["permission_mode"] = str(hook["permission_mode"])[:32]

    # Which process/window this session lives in (for deterministic focus).
    try:
        if event == "SessionEnd":
            p = _proc_cache_path(sid)
            if p and os.path.exists(p):
                os.remove(p)
        else:
            payload.update(process_identity(sid, event))
    except Exception:
        pass

    if os.environ.get("AGENT_WINDOW_NAME"):
        payload["window_name"] = os.environ["AGENT_WINDOW_NAME"]
    if os.environ.get("AGENT_WINDOW_COLOR"):
        payload["window_color"] = os.environ["AGENT_WINDOW_COLOR"]

    try:
        req = urllib.request.Request(
            URL, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=0.5).read()
    except Exception:
        pass


if __name__ == "__main__":
    try:
        main()
    finally:
        sys.exit(0)
