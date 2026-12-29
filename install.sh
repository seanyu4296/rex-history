#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_SRC="$REPO_DIR/bin/rex-history"
BIN_DST="$HOME/.local/bin/rex-history"
PLIST_SRC="$REPO_DIR/launchd/com.rex-history.recorder.plist.tmpl"
PLIST_DST="$HOME/Library/LaunchAgents/com.rex-history.recorder.plist"

chmod +x "$BIN_SRC"
mkdir -p "$HOME/.local/bin"
ln -sf "$BIN_SRC" "$BIN_DST"
echo "Installed CLI symlink: $BIN_DST -> $BIN_SRC"

if [[ "${1:-}" == "--no-launchd" ]]; then
  echo "Skipped LaunchAgent installation (--no-launchd)."
  exit 0
fi

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
sed "s|__REPO_DIR__|$REPO_DIR|g; s|__HOME__|$HOME|g" \
  "$PLIST_SRC" > "$PLIST_DST"

UID_NUM="$(id -u)"
launchctl bootout "gui/$UID_NUM/com.rex-history.recorder" 2>/dev/null || true
launchctl bootstrap "gui/$UID_NUM" "$PLIST_DST"
launchctl kickstart "gui/$UID_NUM/com.rex-history.recorder" 2>/dev/null || true
echo "Loaded LaunchAgent: $PLIST_DST (runs every 5 minutes)"
