#!/bin/zsh
# Commit, pull and push synced ~/.claude memory/config. Run by launchd every 5 min.
cd ~/.claude || exit 1
export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin
log() { print -r -- "$(date '+%F %T') $*"; }
if [ -d .git/rebase-merge ] || [ -d .git/rebase-apply ]; then log "rebase in progress; fix by hand"; exit 1; fi
git add -A
git diff --cached --quiet || git commit -qm "sync from $(scutil --get LocalHostName 2>/dev/null || hostname -s)"
if ! git pull -q --rebase --autostash origin main; then
  git rebase --abort 2>/dev/null
  log "pull conflict; left local commits unpushed"
  osascript -e 'display notification "Memory sync conflict in ~/.claude" with title "claude-config"' 2>/dev/null
  exit 1
fi
git push -q origin HEAD:main 2>&1 | sed "s/^/$(date '+%F %T') push: /"
exit 0
