#!/usr/bin/env bash
# Restart the Ghostty launcher dashboard service (local web UI on port 8457,
# served by ~/.claude/ghostty_dashboard.py). Stops any existing listener, then
# starts a fresh detached instance (no browser pop) logging to a file.
set -u

PORT=8457
LAUNCHER="$HOME/.claude/ghostty-launcher"
LOG="$HOME/.claude/ghostty_dashboard.log"
URL="http://127.0.0.1:$PORT"

listeners() { lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t 2>/dev/null; }

# Normally the launcher runs as a KeepAlive launchd agent. Restart it through
# launchd: killing it and starting a nohup copy makes launchd respawn its own
# copy every few seconds, which crash-loops on the taken port.
AGENT="com.rhmiyakawa.ghostty-launcher"
if launchctl print "gui/$(id -u)/$AGENT" >/dev/null 2>&1; then
  # Stop a stray non-launchd copy holding the port first.
  lpid=$(launchctl print "gui/$(id -u)/$AGENT" | awk '$1=="pid"{print $3; exit}')
  for pid in $(listeners); do
    [ "$pid" = "${lpid:-none}" ] || { echo "Stopping stray copy $pid"; kill "$pid" 2>/dev/null; }
  done
  sleep 1
  echo "Restarting launchd agent ${AGENT}…"
  launchctl kickstart -k "gui/$(id -u)/$AGENT"
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    sleep 0.5
    [ -n "$(listeners)" ] && break
  done
  if [ -n "$(listeners)" ]; then
    echo "✓ Ghostty launcher running at $URL (PID: $(listeners | tr '\n' ' '), launchd, log: $LOG)"
    exit 0
  fi
  echo "✗ launchd agent didn't come up — last log lines:"
  tail -n 8 "$LOG" 2>/dev/null
  exit 1
fi

# 1. Stop any existing service on the port.
pids="$(listeners)"
if [ -n "$pids" ]; then
  echo "Stopping existing service (PID: $(echo "$pids" | tr '\n' ' '))…"
  kill $pids 2>/dev/null
  sleep 1
  pids="$(listeners)"
  if [ -n "$pids" ]; then
    echo "Force-killing…"
    kill -9 $pids 2>/dev/null
    sleep 1
  fi
else
  echo "No existing service on port $PORT."
fi

# 1b. Reap any cockpit ssh tunnels the old dashboard left behind — orphans
# hold the forward ports so the fresh instance can't bind them. (The dashboard
# also cleans up on exit and self-heals stale binds; this is belt-and-braces.)
pkill -f "ssh -N -T.*127\.0\.0\.1:8458" 2>/dev/null || true

# 2. Start a fresh, detached instance (no browser).
echo "Starting Ghostty launcher…"
nohup "$LAUNCHER" --no-browser >"$LOG" 2>&1 &
disown 2>/dev/null || true

# 3. Verify it came up.
for _ in 1 2 3 4 5; do
  sleep 0.5
  [ -n "$(listeners)" ] && break
done

if [ -n "$(listeners)" ]; then
  echo "✓ Ghostty launcher running at $URL (PID: $(listeners | tr '\n' ' '), log: $LOG)"
else
  echo "✗ Failed to start — last log lines:"
  tail -n 8 "$LOG" 2>/dev/null
  exit 1
fi
