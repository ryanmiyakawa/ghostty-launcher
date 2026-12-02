# Agent setup: always-on Claude server + thin-client laptop

This file is written to be followed by a coding agent (Claude Code, Codex)
working alongside a person. It sets up:

- an **always-on Mac at home** (the "server") that runs every Claude Code
  session in tmux, holds the work VPN, and keeps going when the laptop sleeps;
- the **laptop** as a thin client: Ghostty → mosh → tmux on the server, opened
  from this repo's launcher (one card per project);
- **Tailscale** so the server is reachable by name from anywhere;
- **Claude Remote Control** so sessions can be checked and driven from the
  Claude phone app;
- optional extras: Claude memory sync between machines, a plot viewer, and a
  live status dashboard of all sessions.

Repo: <https://github.com/ryanmiyakawa/ghostty-launcher> (public, so never
commit keys, tokens, `.ovpn` profiles, `.env` files or filled-in config).

## How to follow this file (agent)

- Work through the phases in order. Each step has **Do** and **Verify**. Don't
  start the next step until Verify passes. If it fails twice, stop and report.
- Steps marked **[HUMAN]** need the person: a GUI click, a login, a password,
  a browser sign-in, or a policy decision. Stop, tell them exactly what to do,
  and wait for them to confirm. Never work around these (no disabling security
  prompts, no storing their passwords).
- Mark which machine each command runs on: **(server)** or **(laptop)**. From
  the laptop, server commands can run as `ssh rm-mini '<cmd>'` once Phase 2 is
  done.
- Never print secrets (tokens, private keys, `git remote -v` output that may
  embed tokens) into the conversation.
- Ask before anything hard to undo (deleting files, changing FileVault,
  overwriting an existing `~/.tmux.conf` or `~/.ssh/config` entry; back those
  up first).

## 0. Values to collect first [HUMAN]

Ask the person for these, and keep them for later steps:

| Variable | Meaning | Example |
| --- | --- | --- |
| `SERVER_TS_NAME` | Tailscale name the server will get | `atlas` |
| `USER` | macOS short username. **Use the same one on both Macs**: Claude keys project memory by absolute path, so identical paths keep memory and launcher entries working on both | `lsmith` |
| `REPOS` | Repos to run on the server, with their laptop paths (cloned at the **same path** on the server) | `~/Documents/EUVT/foo` |
| `VPN_PROFILE` | Their own EUVT OpenVPN `.ovpn` file (on the laptop) | `~/Downloads/euvtech.ovpn` |
| `VPN_CONF` | Site values for `deploy/server/euvtech-split.conf.example` (subnets, DNS, gateway host); get them from a colleague, not from this repo | — |
| FileVault decision | Off = server comes back unattended after any reboot (auto-login). On = safer at rest, but each reboot needs someone at the keyboard | — |

**Naming constraint:** the launcher reaches the server through the fixed SSH
alias **`rm-mini`** (constant `MINI_SSH` in `ghostty_dashboard.py`). Phase 2
creates that alias pointing at `SERVER_TS_NAME`, so no code change is needed.
The launcher UI labels the server column "Minerva"; that's cosmetic.

## Phase 1: Server basics (at the server, or over Screen Sharing)

1. **Power** (server). Do: `sudo pmset -a sleep 0 disksleep 0 autorestart 1 womp 1` [HUMAN: sudo password].
   Verify: `pmset -g | grep -E ' sleep|autorestart'` shows `sleep 0` and `autorestart 1`.
2. **Auto-login** [HUMAN]. System Settings → Users & Groups → Automatically log in as `USER`
   (requires FileVault off; see the decision in Phase 0).
   Verify: person confirms; after a test reboot the desktop comes up with no login.
3. **No automatic macOS installs** [HUMAN]. System Settings → General → Software Update →
   Automatic updates: turn off "Install macOS updates" (they reboot and kill every tmux session).
4. **Remote Login and Screen Sharing** [HUMAN]. System Settings → General → Sharing:
   Remote Login on (only `USER`), Screen Sharing on.
   Verify (server): `sudo systemsetup -getremotelogin` → `On`.

## Phase 2: Tailscale and SSH

1. **Install Tailscale** on server, laptop and phone, one account [HUMAN: login in each app].
   Verify: `tailscale status` (either Mac) lists all three devices.
2. **Name the server** (server): `tailscale set --hostname=SERVER_TS_NAME`.
   [HUMAN] In the Tailscale admin console, disable key expiry for the server.
   Verify (laptop): `ping -c1 SERVER_TS_NAME` succeeds.
3. **SSH alias** (laptop). Back up `~/.ssh/config`, then append:

   ```
   Host rm-mini SERVER_TS_NAME
       HostName SERVER_TS_NAME
       User USER
       IdentityFile ~/.ssh/id_ed25519
       IdentitiesOnly yes
       ServerAliveInterval 30
   ```

   `IdentitiesOnly` avoids "Too many authentication failures" when the agent holds many keys.
   If `~/.ssh/id_ed25519` doesn't exist, create it with `ssh-keygen -t ed25519` [HUMAN: passphrase choice].
4. **Key login** (laptop): `ssh-copy-id rm-mini` [HUMAN: server password once].
   Verify: `ssh -o BatchMode=yes rm-mini true && echo ok` prints `ok`, both on home Wi-Fi and on a phone hotspot.

## Phase 3: Server tools and Claude

1. **Homebrew** (server). Install from <https://brew.sh>, then make sure `~/.zprofile` contains
   `eval "$(/opt/homebrew/bin/brew shellenv)"` (the launcher runs remote commands through `zsh -l`).
   Also add `export PATH="$HOME/.local/bin:$PATH"` to `~/.zprofile`.
   Verify (laptop): `ssh rm-mini 'zsh -lc "command -v brew"'` prints a path.
2. **Packages** (server): `brew install tmux mosh openvpn git node fzf uv` (plus what the repos need).
   Verify (laptop): `ssh rm-mini 'zsh -lc "command -v tmux mosh-server openvpn"'` prints three paths.
   The launcher expects `mosh-server` at `/opt/homebrew/bin/mosh-server` (Apple Silicon Homebrew).
3. **Claude Code** (server): install it (same method as the laptop), then [HUMAN] at the server's
   own screen run `claude` once and log in with the subscription account.
   Verify (laptop): `ssh rm-mini 'zsh -lc "claude -p \"say ok\""'` returns a reply.
   If it says it's not logged in over SSH (keychain locked): [HUMAN] run `claude setup-token` on the
   server, save `export CLAUDE_CODE_OAUTH_TOKEN=…` in `~/.claude-token` (`chmod 600`), and add
   `[ -f ~/.claude-token ] && . ~/.claude-token` to `~/.zprofile`. Never echo the token.
4. **Claude config** (laptop → server): copy `~/.claude/CLAUDE.md`, `~/.claude/skills/` and
   `~/.claude/settings.json` to the server with `scp -r`. Do not copy `~/.claude/projects/`
   (history), `.credentials*`, or anything with tokens. Add a section to the server's
   `~/.claude/CLAUDE.md` saying: this machine is headless over mosh, so never call `plt.show()` or
   open viewers; save images to `~/view/` and give the link `http://SERVER_TS_NAME:8800/<file>`;
   bind dev servers to `0.0.0.0` and give `http://SERVER_TS_NAME:<port>`.
5. **Git access** (server): `ssh-keygen -t ed25519` (a **new** key; never copy the laptop's), then
   [HUMAN] add the public key to GitHub/Bitbucket.
   Verify: `ssh -T git@github.com` greets the user.
6. **Clone repos** (server) at the same absolute paths as on the laptop (see `REPOS`). If a laptop
   remote URL has a token embedded in it, use the SSH URL on the server instead.
   [HUMAN] Run `claude` once in each repo on the server to trust the folder.
   Verify: `git -C <path> status` works for each.

## Phase 4: Terminal plumbing (from the laptop)

1. **Ghostty** (laptop): install Ghostty (<https://ghostty.org>) if missing.
2. **Ghostty terminfo** (laptop):
   `TERMINFO_DIRS=/Applications/Ghostty.app/Contents/Resources/terminfo infocmp -x xterm-ghostty | ssh rm-mini -- tic -x -`
   Verify: `ssh rm-mini 'infocmp xterm-ghostty >/dev/null && echo ok'`.
3. **tmux config** (server): back up any existing `~/.tmux.conf`, then copy
   [`deploy/mini/tmux.conf`](mini/tmux.conf) to `~/.tmux.conf`. It sets mouse scroll, 100k
   scrollback, truecolor, Shift+Enter for Claude, and copy-to-laptop-clipboard through mosh
   (OSC 52 override).
   Verify: `ssh rm-mini 'tmux -f ~/.tmux.conf start-server \; show -g history-limit'` → `100000`.
4. **mosh smoke test** [HUMAN]: on the laptop run
   `mosh --server=/opt/homebrew/bin/mosh-server rm-mini -- /bin/zsh -lc 'tmux new -A -s test'`.
   If macOS on the server asks to allow `mosh-server` through the firewall, click Allow.
   The person closes the lid, reopens, and confirms the session is intact; drag-selects text and
   confirms it pastes on the laptop. Then `tmux kill-session -t test` (server).

## Phase 5: Launcher (laptop)

1. **Clone and install** (laptop):
   `git clone https://github.com/ryanmiyakawa/ghostty-launcher ~/ghostty-launcher && ~/ghostty-launcher/install-mac.sh --launcher`
   Verify: `curl -s localhost:8457/api/projects` returns JSON.
2. **Add projects**. In the browser at <http://localhost:8457>, Launcher tab → add a project per
   repo: directory = the path, home = the server column, tmux and mosh on. Or edit
   `~/.claude/ghostty_dashboard_config.json` directly (a JSON list; back it up first, and reload
   any open launcher page afterwards, since an open page re-saves its own copy). Example entry:

   ```json
   {
     "name": "foo",
     "icon": "📁",
     "directory": "/Users/USER/Documents/EUVT/foo",
     "ssh": null,
     "home": "mini",
     "hosts": ["mini"],
     "tmux_session": "foo",
     "tmux": true,
     "transport": "mosh",
     "area": "euvt",
     "background": "#022736",
     "foreground": "#b6f793"
   }
   ```

   Optional fields: `forward_ports` (e.g. `[5173, 3000]`: tunnels those server ports to laptop
   `localhost` while the session runs), `needs_vpn` (`["euvtech"]`), `sync_extra`
   (gitignored files such as `.env` to copy when moving a project between machines).
   Verify: clicking the card opens a colored Ghostty window in that repo on the server; clicking
   again focuses it instead of opening a second one (needs step 3).
3. **Hammerspoon** (laptop, for focusing existing windows): `brew install --cask hammerspoon`,
   append the marked block from [`deploy/hammerspoon-cockpit.lua`](hammerspoon-cockpit.lua) to
   `~/.hammerspoon/init.lua`, [HUMAN] grant Hammerspoon Accessibility permission and reload it.
   Verify: `curl -s 'localhost:8460/focus?title=x'` answers (any response, not connection refused).
4. **Dock app** (optional): `~/ghostty-launcher/make-cockpit-app.sh` builds a native window app.

## Phase 6: EUVT VPN on the server (split tunnel)

The EUVT OpenVPN server pushes a full tunnel; this sends only EUVT subnets through it, so the
server's other traffic stays on the home connection. It needs a browser SAML login on every
connect.

1. **Install** (laptop → server):
   `scp deploy/server/euvtech-split rm-mini:.local/bin/ && ssh rm-mini 'chmod +x ~/.local/bin/euvtech-split; mkdir -p ~/.vpn; chmod 700 ~/.vpn'`
   then `scp VPN_PROFILE rm-mini:.vpn/euvtech.ovpn`.
2. **Site config** (server): copy `deploy/server/euvtech-split.conf.example` to
   `~/.vpn/euvtech-split.conf` and fill in `VPN_CONF` [HUMAN supplies the values]. `chmod 600`.
   This file and the `.ovpn` never go into any repo.
3. **Launcher card** (laptop): add to `~/.claude/ghostty_dashboard_config.json` (the name and
   `tmux_session` must be exactly these; the launcher's VPN Connect button looks for them):

   ```json
   {
     "name": "VPN euvtech",
     "icon": "🔐",
     "directory": "~",
     "command": "euvtech-split",
     "ssh": null,
     "home": "mini",
     "hosts": ["mini"],
     "tmux_session": "VPN-euvtech-mini",
     "area": "system",
     "background": "#30003d",
     "foreground": "#ffffff"
   }
   ```

4. **Connect** [HUMAN]: click the card, type the server's sudo password, open the printed
   sign-in URL on the laptop or phone and log in.
   Verify (server): `ssh` to an EUVT host works, and `curl -s ifconfig.me` still shows the home
   IP (not EUVT's).
   Rules: disconnect with **Ctrl-C** in that window. Closing the window makes openvpn restart and
   orphans the tunnel (cleanup: `sudo pkill -f 'openvpn --config .*euvtech'`). Run only one
   euvtech client at a time; quit the OpenVPN Connect app on that machine.

## Phase 7: Remote Control (phone)

1. **Enable once** [HUMAN] (server, in a terminal session): in one repo run
   `claude remote-control` and answer the "Enable Remote Control?" prompt, then Ctrl-C.
   Under launchd nobody can answer it and the agent exits every 30 s.
2. **One LaunchAgent per repo** (server): fill in
   [`deploy/server/com.example.claude-rc.plist`](server/com.example.claude-rc.plist)
   (`__LABEL__`, `__HOME__`, `__PROJECT_DIR__`, `__CLAUDE__` = `command -v claude`,
   `__PREFIX__`), save as `~/Library/LaunchAgents/<label>.plist`, then
   `mkdir -p ~/Library/Logs/claude-rc && launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<label>.plist`.
   Verify: `launchctl print gui/$(id -u)/<label> | grep state` → `running`, and the log shows no
   repeated restarts.
3. [HUMAN] Open the Claude phone app (or claude.ai/code): the server's sessions appear; send one
   a message and see it answer.

## Phase 8: Optional extras

- **Plot viewer** (server): `mkdir -p ~/view`, copy
  [`deploy/server/view-server.py`](server/view-server.py) to `~/.local/bin/` (a thumbnail
  gallery, newest first, deletes files older than 30 days), fill in
  [`deploy/server/com.example.view-server.plist`](server/com.example.view-server.plist), load it
  like the RC agent. Verify (laptop): `curl -sI http://SERVER_TS_NAME:8800/ | head -1` → `200`.
  If the server's macOS firewall is on, [HUMAN] allow incoming connections for python3.
- **Memory sync** (only if Claude also runs on the laptop): make `~/.claude` on both machines a
  git repo pushed to a **private** remote [HUMAN: create the private repo]. Install
  [`deploy/sync/claude-dir.gitignore`](sync/claude-dir.gitignore) as `~/.claude/.gitignore`
  (a whitelist; add one `!/projects/<key>/` line per shared project, where `<key>` is the project
  path with `/` replaced by `-`), [`deploy/sync/claude-dir.gitattributes`](sync/claude-dir.gitattributes)
  as `~/.claude/.gitattributes`, [`deploy/sync/sync.sh`](sync/sync.sh) as `~/.claude/sync.sh`, and the
  filled-in [`deploy/sync/com.example.claude-config-sync.plist`](sync/com.example.claude-config-sync.plist)
  as a LaunchAgent on each machine. Before the first push, run `git -C ~/.claude status` and check
  that only memory, CLAUDE.md, skills and these sync files are staged (no credentials, no
  `.jsonl` transcripts).
- **Session status dashboard** (the launcher's Cockpit tab): on the server, clone this repo and
  run `./install-mac.sh` (no flag), then merge the `hooks` block of
  [`deploy/hooks.json`](hooks.json) into `~/.claude/settings.json` on both machines. On the
  laptop, add `{"name": "server", "ssh": "rm-mini", "local_port": 9010}` to the `hosts` list
  in `~/.claude/agent-cockpit-hosts.json` (see [`config/hosts.example.json`](../config/hosts.example.json)).
- **Drag-and-drop files from the laptop**: dropping a Finder file into a server window pastes
  a laptop path. With this, the server copies it to the **same path** (works because both
  machines share the home path), automatically in Claude prompts and with `lpull <path>` in a
  shell. Files in [`deploy/dropin/`](dropin/).
  1. [HUMAN] Laptop: System Settings → General → Sharing → Remote Login on, only `USER`.
  2. Server: `ssh-keygen -t ed25519 -N "" -C server-lpull -f ~/.ssh/id_ed25519_laptop`, and add a
     `Host laptop` entry (HostName = the laptop's Tailscale name, that key, `IdentitiesOnly yes`,
     `BatchMode yes`, `ConnectTimeout 5`).
  3. Laptop: copy `serve-file` to `~/.local/bin/`, then append to `~/.ssh/authorized_keys`:
     `from="<server Tailscale IP>",restrict,command="/Users/USER/.local/bin/serve-file" <server's id_ed25519_laptop.pub>`.
     The key can then only read files in the laptop's home folder (not `Library` or hidden
     files): no shell, no writes, no port forwarding.
  4. Server: copy `lpull` and `lpull-hook.py` to `~/.local/bin/`, and add a `UserPromptSubmit`
     hook to `~/.claude/settings.json`:
     `{"hooks": [{"type": "command", "command": "python3 ~/.local/bin/lpull-hook.py", "timeout": 130}]}`.
     The hook only fetches single files up to 200 MB; folders and bigger files need `lpull`.
  Verify (server): `lpull ~/Desktop/<some file>` prints `pulled:`; `ssh laptop "cat ~/.ssh/config"`
  is denied.
- **Large data**: if the server's disk is small, mount a NAS share and tell Claude in the server's
  CLAUDE.md to put big outputs there (code and venvs stay on the internal disk).
- **Surviving reboots**: tmux sessions don't survive a reboot; reopen them from the launcher and
  use `claude --resume`.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| Server windows from the launcher open and close instantly | `mosh` not found under launchd's PATH, or `mosh-server` not at `/opt/homebrew/bin` | Check `ssh rm-mini 'ls /opt/homebrew/bin/mosh-server'`; pull the latest launcher (it adds Homebrew to PATH) |
| `claude`/`gh` "not logged in" over SSH | Logins live in the keychain, locked over SSH | Phase 3 step 3 token; `gh auth login --with-token` |
| RC agent restarts every 30 s | Enable prompt never answered, or folder not trusted | Phase 7 step 1; run `claude` once in the folder |
| tmux copy doesn't reach the laptop clipboard | mosh drops tmux's OSC 52 format | Use `deploy/mini/tmux.conf` (has the override) |
| "Too many authentication failures" | SSH agent offers every key | `IdentitiesOnly yes` (Phase 2 step 3) |
| VPN "Invalid RelayState", or a ghost tunnel | Two openvpn clients, or the window was closed instead of Ctrl-C | One client only; `sudo pkill -f 'openvpn --config .*euvtech'`, reconnect |
| All sessions gone in the morning | macOS auto-update rebooted the server | Phase 1 step 3 |
| A launcher project lost settings | An old open launcher page saved over the config | Reload the page before editing; restore from a backup |
