#!/usr/bin/env bash
# Install/refresh on this Mac: symlink the repo scripts into ~/.claude and load
# the collector launchd service. With --launcher, also install and load the
# launcher/dashboard agent (com.rhmiyakawa.ghostty-launcher, port 8457).
# Idempotent — safe to re-run after pulling.
# Usage: ./install-mac.sh [--launcher]
# The Cockpit labels this machine's sessions "mac"; set COCKPIT_MACHINE to name
# it otherwise (e.g. COCKPIT_MACHINE=minerva ./install-mac.sh on a server).
set -euo pipefail

REPO="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$HOME/.claude"

# Standard paths -> repo (keeps settings.json hooks + plists stable).
ln -sf "$REPO/collector.py"         "$HOME/.claude/agent-collector.py"
ln -sf "$REPO/emit.py"              "$HOME/.claude/agent-status-emit.py"
ln -sf "$REPO/ghostty_dashboard.py" "$HOME/.claude/ghostty_dashboard.py"

mkdir -p "$HOME/Library/LaunchAgents"

# Copy a plist into LaunchAgents with the repo's home path swapped for this
# user's, then (re)load it.
install_agent() {  # <plist file in deploy/> <label>
  sed -e "s#/Users/rhmiyakawa#$HOME#g" \
      -e "s#<string>mac</string>#<string>${COCKPIT_MACHINE:-mac}</string>#" \
      "$REPO/deploy/$1" > "$HOME/Library/LaunchAgents/$1"
  launchctl bootout "gui/$(id -u)/$2" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/$1"
}

# Collector launchd service (every machine whose sessions show in the Cockpit).
install_agent com.rhm.agent-collector.plist com.rhm.agent-collector
echo "✓ Collector loaded."

# --launcher: also run the dashboard/launcher (laptop only) on :8457.
if [ "${1:-}" = "--launcher" ]; then
  ln -sf "$REPO/ghostty-launcher" "$HOME/.claude/ghostty-launcher"
  install_agent com.rhmiyakawa.ghostty-launcher.plist com.rhmiyakawa.ghostty-launcher
  echo "✓ Launcher loaded: http://127.0.0.1:8457"
fi
echo "  Ensure deploy/hooks.json's 'hooks' block is present in ~/.claude/settings.json."
