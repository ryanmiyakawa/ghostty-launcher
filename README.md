# Ghostty Launcher + Agent Cockpit

A browser-based dashboard (port 8457) with three tabs:

- **🛩️ Cockpit** — live status of every running Claude Code session across all
  your machines (Mac + SSH-only VPSes): 🟢 working / 🔴 needs you / 🔵 done / ⚪ stale,
  with the conversation name, what Claude last said, subagent count, and each
  session color-matched to its Ghostty window.
- **Launcher** — launch Ghostty terminals with per-project colors / SSH targets.
- **History** — git-backed per-project status board (focus / blocker / next).

![Python 3](https://img.shields.io/badge/python-3.6+-blue) ![No Dependencies](https://img.shields.io/badge/dependencies-none-green)

## The Cockpit — how it works

Live status is driven by **Claude Code hooks**, not polling or git, so it's
reliable and real-time. Three pieces:

| Component | Runs where | Role |
|-----------|-----------|------|
| `emit.py` | every machine (as a hook) | maps each hook event to a session state + enriches it (title, activity, subagents) and POSTs to the local collector |
| `collector.py` | every machine (`127.0.0.1:8458`, localhost-only) | holds that machine's live sessions in memory, serves `GET /status` |
| `ghostty_dashboard.py` | Mac only (`127.0.0.1:8457`) | maintains one SSH tunnel per VPS, merges all collectors, serves the Cockpit UI |

Nothing binds a public port. The only cross-machine traffic is the SSH tunnels
the dashboard owns (the Mac initiates them, so NAT is a non-issue). A dead tunnel
just greys out that machine's card.

### Click-to-focus terminal windows

Clicking a session card — or its hover **⤢** button — raises the matching
terminal window (Ghostty or iTerm2). This works for **remote sessions too**:
Claude Code sets the terminal title via escape sequences, which pass through
ssh, so the local window SSHed into a server shows the *remote* session's live
task title and can be matched the same way. Plain clicks on the card
background only: clicks on inner controls, clicks while the card is in edit
mode, and the click that trails a drag-reorder never trigger it. The plumbing:

- The **Launcher** stamps every window it opens with `--title=<project name>`
  (Ghostty's `title` config key, which also locks the title against shell/OSC
  overrides), so each window has a deterministic, matchable name.
- **Hammerspoon** runs a tiny focus server on `127.0.0.1:8460`
  (`GET /focus?title=…&alt=…&hint=…` → tries each needle in order against every
  Ghostty window title, case-insensitive contains, and `:focus()`es the first
  match). The needles: the launcher-stamped title, the session's cwd basename,
  and the session's **AI task summary** (the `ai-title` record Claude Code
  writes to its transcript — the same text it retitles unlocked windows with,
  so windows *not* launched from the Launcher usually still match). Ghostty
  runs **one process per window**, so the matcher iterates every instance from
  `applicationsForBundleID("com.mitchellh.ghostty")`.
  Install `deploy/hammerspoon-cockpit.lua` — append its
  `-- >>> agent-cockpit … -- <<< agent-cockpit` block to
  `~/.hammerspoon/init.lua`, then reload Hammerspoon. It needs Hammerspoon's
  **Accessibility** permission to raise windows.
- The dashboard proxies `GET /api/focus?title=…&alt=…&hint=…` to that server
  (short timeout, graceful failure), so the browser never talks to Hammerspoon
  directly.

Any session with a match candidate is clickable; cards with none stay inert.
Candidate differences by locality: local sessions get the launcher-stamped
title, cwd basename, and a **click-time fresh re-read** of the ai-title from
the local transcript. Remote sessions try, in order: (1) the launcher SSH
project name **joined by ssh target** — a launcher project whose `ssh` points
at the same box as the host entry names the locked window those sessions live
in; (2) the hook-delivered `title_hint` (Claude's ai-title passes through ssh,
so it matches manually-SSHed *unlocked* windows — a locked `--title` hides
it); (3) **ssh-process discovery**: Hammerspoon finds the interactive
`ssh <target>` process and focuses the terminal window that owns it —
Ghostty via pid ancestry (one process per window), iTerm2 via tty→session
match — deterministic even for locked-title windows, so remote cards on a
known host are always focusable. No cwd basename for remote (a remote path
fragment could false-match an unrelated local window) and no click-time
re-read (the transcript lives on the VPS; hint staleness is one hook event).

### Setup

The cockpit's **CODEX WEEK** fuel gauge shows the percentage of your weekly
Codex allowance remaining, with its reset time underneath. Hover for the used
percentage and full reset date. This is a subscription usage allowance, not a
fixed number of tokens. It uses the documented
[`account/rateLimits/read`](https://learn.chatgpt.com/docs/app-server#6-rate-limits-chatgpt)
method through a short-lived `codex app-server` and your existing Codex login.
No model turn is started and the dashboard never reads or returns credentials.
Install/sign in to the Codex CLI first; `CODEX_BIN` can override its location
(Homebrew, local-bin, and nvm installations are discovered automatically).
The browser checks every minute and the server caches for two minutes. Failed
refreshes show the last known value marked **cached**, until that week's reset;
without a weekly quota, the Codex gauge hides. Claude's gauges refresh separately.

- **This Mac:** `./install-mac.sh` (symlinks + collector launchd service), and make
  sure `deploy/hooks.json`'s `hooks` block is in `~/.claude/settings.json`.
- **A VPS:** clone this repo there, run `./install-remote.sh <label>`, merge the
  hooks block into that machine's `~/.claude/settings.json`, then add the host to
  `~/.claude/agent-cockpit-hosts.json` on the Mac (see `config/hosts.example.json`)
  and restart the dashboard.

Session cards inherit their name + color by matching the working directory against
your Launcher projects (`ghostty_dashboard_config.json`) — one source of truth.

## Launcher / History features

- Launch Ghostty terminals with custom background/foreground colors per project
- SSH session support — launch directly into remote servers
- Add, edit, and delete project entries from the web UI
- **History** tab: per-project status cards (focus / blocker / next) + git history
- Zero dependencies — pure Python standard library

## Usage

```bash
python3 ghostty_dashboard.py
```

This starts a local server on port 8457 and opens the dashboard in your browser.

Click a project card to launch a Ghostty window. Click **+** to add a new project. Hover over a card and click **Edit** to modify or delete it.

### Installed layout

On this machine the launcher is wired into `~/.claude` via symlinks that point
back at this repo, so edits here are the live code:

- `~/.claude/ghostty_dashboard.py` → `ghostty_dashboard.py` (the server + UI)
- `~/.claude/ghostty-launcher` → `ghostty-launcher` (wrapper that execs the `.py`)
- `~/.claude/restart-ghostty-launcher.sh` → `restart-ghostty-launcher.sh`

Restart the running service after editing:

```bash
bash ~/.claude/restart-ghostty-launcher.sh
```

### Agent Cockpit.app (Dock / Spotlight app)

```bash
./make-cockpit-app.sh
```

Builds `~/Applications/Agent Cockpit.app` (bundle id
`com.rhmiyakawa.agent-cockpit`): a small native Cocoa app,
`macos/AgentCockpit.swift`, compiled with `swiftc` (needs the Xcode command
line tools), with the icon from `assets/icon-1024.png`, ad-hoc code-signed. It
shows the dashboard at `http://127.0.0.1:8457` in a WKWebView window, so it
behaves like a normal app:

- one process, one main window, with a Dock running indicator while open;
- clicking the Dock icon or launching it again (Finder, Spotlight, `open`)
  focuses the existing window, or reopens it if it was closed;
- closing the window keeps the app running; Cmd-Q quits;
- the window size and position are remembered, and localStorage persists;
- the Edit menu makes Cmd-C/V/X/A/Z work in inputs; Cmd-R reloads;
- links and `window.open()` to non-localhost URLs (e.g. the VPN SAML sign-in)
  open in the default browser. Localhost pop-ups (the `/project` info page)
  open as a second app window. `alert`/`confirm`/`prompt` are native dialogs;
- if the dashboard isn't reachable, it shows a "waiting" page and retries
  every 2 s. The launchd agent is responsible for restarting the server.

Re-running the script rebuilds in place at the same path and bundle id, so a
Dock icon pinned to it keeps working. If the app is running, the script quits
it and launches it again after the rebuild.

## Requirements

- Python 3.6+
- [Ghostty](https://ghostty.org) installed at `/Applications/Ghostty.app` (macOS)
- No pip dependencies

## Configuration

Project entries are saved to `ghostty_dashboard_config.json` (in `~/.claude`).
This file is created automatically when you add your first project through the UI
and is gitignored. The Status board reads from the separate `~/project-status`
repo (`status.json` + `status/*.json`).
