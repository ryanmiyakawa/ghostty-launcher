# Mac mini: always-on Claude host

SSH alias: `rm-mini` (Tailscale name `ryans-mac-mini`). Status as of 2026-11-28: sections 1–3, 5 done; §4 auth pending; §6 has hp3 + www-next.

The laptop is a thin client: Ghostty (laptop) → mosh → tmux (mini) → claude.
Closing the laptop only detaches; sessions keep running on the mini.
Work servers (EUVT / CXRO) run their own claude in tmux, driven via Remote Control.

## 1. macOS basics (on the mini)
- [x] System Settings → Energy: **Prevent automatic sleeping**, **Start up automatically after a power failure**, **Wake for network access**.
      CLI equivalent: `sudo pmset -a sleep 0 disksleep 0 autorestart 1 womp 1`
- [ ] System Settings → General → Sharing → **Remote Login** on (only your user).
- [x] Automatic login (Users & Groups) so it comes back after a reboot.
      Note: macOS won't allow auto-login with FileVault on. Decide which matters more.
      With FileVault on, a reboot needs someone at the keyboard (or `sudo fdesetup authrestart` for planned restarts).
- [ ] Software Update: turn off auto-*install* of macOS updates (they reboot and kill tmux). Updating by hand is fine.

## 2. Network
- [ ] Install Tailscale, log in, and name the machine `mini` (MagicDNS). The laptop already resolves `mini`.
- [ ] Laptop: `ssh-copy-id mini`, then confirm `ssh mini` works without a password.
- [ ] Optional: in the Tailscale admin, disable key expiry for the mini.

## 3. Tools (on the mini)
- [x] Homebrew. Make sure `eval "$(/opt/homebrew/bin/brew shellenv)"` is in **`~/.zprofile`**
      (the launcher runs remote commands through `zsh -l`, which reads it).
- [x] `brew install tmux mosh fzf git node` (plus whatever your projects need).
- [x] Install Claude Code, and Codex if you want it there too.
- [x] First mosh connection: if the firewall prompts about `mosh-server`, click Allow.
      (System Settings → Network → Firewall → Options, if you missed it.)
- [x] `cp deploy/mini/tmux.conf ~/.tmux.conf` (from a clone of this repo on the mini)

## 4. Claude auth that works over SSH
Claude Code stores its login in the macOS Keychain, which is often locked in SSH sessions.
- [ ] On the mini (at the keyboard or over Screen Sharing): `claude setup-token`
- [ ] Save the token: `echo 'export CLAUDE_CODE_OAUTH_TOKEN=…' > ~/.claude-token && chmod 600 ~/.claude-token`
- [ ] Add `[ -f ~/.claude-token ] && . ~/.claude-token` to `~/.zprofile`
- [ ] Copy over `~/.claude/CLAUDE.md`, `skills/`, `settings.json`, and the agents and hooks you want on the mini.
      Leave out `projects/` (session history) and any credentials.

## 5. Terminal plumbing (from the laptop)
- [x] Install Ghostty's terminfo on the mini: `TERMINFO_DIRS=/Applications/Ghostty.app/Contents/Resources/terminfo infocmp -x xterm-ghostty | ssh rm-mini -- tic -x -`
- [x] Smoke test: `mosh --server=/opt/homebrew/bin/mosh-server rm-mini -- /bin/zsh -lc 'tmux new -A -s test'`
      Close the lid, reopen it, and check the session is still there. Scroll with the trackpad, and copy text back to the laptop clipboard.

## 6. Repos
- [ ] Make a **new** SSH key on the mini for GitHub (`ssh-keygen -t ed25519`). Don't copy the laptop's key.
- [ ] Clone the projects you'll run there. Using the same paths as the laptop
      (`~/Documents/Sites/...`) keeps launcher entries and memory paths familiar.
      Note: Claude's per-project memory is keyed by path, so the same path means the same memory folder name.
- [x] Decide how memory/handoffs sync between machines. They don't sync by default. Options: keep a project's
      sessions on one machine, or sync `~/.claude/projects/*/memory/` (e.g., a private git repo).
      → Done: ~/.claude is a git repo synced by ~/.claude/sync.sh every 5 min.

## 7. Launcher entries (laptop)
In the launcher's add/edit form:
- SSH: `rm-mini`
- Directory: the path on the mini (e.g., `~/Documents/Sites/Hooktheory/dev/htdocs`)
- ✅ Persistent tmux session, ✅ mosh

Each one opens a colored Ghostty window attached to a tmux session named after the project.
Launching it again reattaches instead of starting a duplicate.

## 8. Work servers (EUVT / CXRO), Remote Control
While on that institution's VPN:
- [ ] Check the server can reach Anthropic: `curl -sI https://api.anthropic.com | head -1`
- [ ] Copy `tmux.conf` there and install the Ghostty terminfo the same way.
- [ ] Launcher entry: SSH = server, ✅ tmux, (mosh only if it's installed there and UDP isn't blocked).
- [ ] Inside it, start the RC host: `claude remote-control` (one process, many sessions).
      Drop the VPN. Then drive sessions from the Claude app or claude.ai/code. Cmd-click opens a session in its own window.
- You only need the VPN again if the server reboots or the RC process dies.

## 9. Later
- Notifications: a Claude Code `Notification` hook → ntfy/Pushover, saying "<project> needs input".
- Surviving reboots: `tmux-resurrect` + `tmux-continuum`. They restore session layouts, but `claude --resume` is still manual.

## 10. Work VPNs on the mini (split tunnel only; set up 2026-11-28)
- **CXRO / cxrodev2:** `rose.lbl.gov` OpenVPN (cert auth) runs as LaunchDaemon `com.rhmiyakawa.vpn-rose`
  (`/Library/LaunchDaemons/`, profile `~/.vpn/rose.ovpn`, log `/var/log/vpn-rose.log`). `--route-nopull` routes only
  `192.168.1.0/24`. On the mini, `ssh cxrodev2` → `192.168.1.50` (same host key as cxro-dev2.dhcp.lbl.gov).
  Restart: `sudo launchctl kickstart -k system/com.rhmiyakawa.vpn-rose`.
- **euvtech / ap3-gateway:** needs a SAML browser login each connect. Launcher entry **VPN euvtech @mini** runs
  `~/.local/bin/euvtech-split` (profile `~/.vpn/euvtech.ovpn`) in tmux. Enter sudo, open the printed URL on any device.
  Routes only euvtech subnets + the gateway's address. Ctrl-C to disconnect (don't just kill the window).
- SSH key `id_ed25519_cxrodev` + entries for cxrodev2 / egil-rose / ap3-gateway / ap3-gateway-rm are in the mini's `~/.ssh/config`.

## 11. NAS storage for large data (set up 2026-11-28)

- [x] Synology share `mini-data` + NAS user `mini` (R/W on that share only).
- [x] On the mini: Finder ⌘K `smb://socsy-bear-nas.local/mini-data`, log in as `mini`, save to keychain.
- [x] `~/.local/bin/mount-nas` + LaunchAgent `com.rhmiyakawa.mount-nas` keep it mounted at `/Volumes/mini-data`; `~/nas` symlink.
- [x] Global `~/.claude/CLAUDE.md` section tells Claude on the mini to put large data under `~/nas/`.

## 12. Name "minerva" + plot viewer (2026-11-29; briefly "hermes", then "athena")

- [x] Tailscale name `minerva` (`Tailscale set --hostname=minerva`); laptop `~/.ssh/config` is `Host minerva rm-mini`, HostName `minerva`, HostKeyAlias unchanged. The launcher still uses `rm-mini` internally (MINI_SSH), which works as the alias.
- [ ] macOS computer name (needs sudo, run on the mini): `sudo scutil --set ComputerName minerva; sudo scutil --set LocalHostName minerva; sudo scutil --set HostName minerva`
- [x] Plot viewer: `~/.local/bin/view-server.py` + LaunchAgent `com.rhmiyakawa.view-server` serve `~/view` at `http://minerva:8800` (30-day auto-delete).
- Any dev server bound to 0.0.0.0 is reachable at `http://minerva:<port>` (mini firewall off).
