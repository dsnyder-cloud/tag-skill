#!/bin/sh
# Keeps Tag's listener running on this Mac (starts at login, restarts if it stops).
# Usage: ./listener-mac.sh install | remove | stop | start | status
# stop pauses it until start (or install): a plain Tag run starts a listener that is set up and not running,
# but leaves a paused one alone.
set -eu
base="$(cd "$(dirname "$0")" && pwd)"
label="cloud.tag-skill.listener"
plist="$HOME/Library/LaunchAgents/$label.plist"
paused="$base/.state/listener-paused"
case "${1:-status}" in
  install)
    mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
    # macOS lets a program it starts in the background read an external or network drive only after you allow it once.
    # The listener is started with Tag's own Python so that the question names one program.
    keys="$base/keys"
    [ "$base" = "/Volumes/Storage/AI Projects/projects/tag-skill" ] && keys="/Volumes/Storage/AI Projects/credentials/tag"
    mkdir -p "$base/.runtime/tmp"
    cat > "$plist" <<P
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key><array><string>$base/.runtime/env/bin/python3.12</string><string>-B</string><string>$base/tag/scripts/tag.py</string><string>listen</string></array>
  <key>EnvironmentVariables</key><dict>
    <key>TAG_KEYS_DIR</key><string>$keys</string>
    <key>PATH</key><string>$base/.runtime/bin:$base/.runtime/env/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>TMPDIR</key><string>$base/.runtime/tmp</string>
    <key>PYTHONDONTWRITEBYTECODE</key><string>1</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>60</integer>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/tag-skill-listener.log</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/tag-skill-listener.log</string>
</dict></plist>
P
    launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$plist"
    rm -f "$paused"
    echo "Listener installed. Check it with: ./run managers"
    ;;
  stop)
    mkdir -p "$base/.state"
    date "+%Y-%m-%d %H:%M:%S" > "$paused"
    launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
    echo "Listener stopped and paused. Start it again with: ./listener-mac.sh start"
    ;;
  start)
    [ -f "$plist" ] || { echo "The listener is not set up. Set it up with: ./listener-mac.sh install"; exit 1; }
    launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$plist"
    rm -f "$paused"
    echo "Listener started."
    ;;
  remove)
    launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
    rm -f "$plist" "$paused"
    echo "Listener removed."
    ;;
  status)
    [ -f "$paused" ] && echo "Paused since $(cat "$paused"). Start it with: ./listener-mac.sh start"
    launchctl print "gui/$(id -u)/$label" 2>/dev/null | grep -E "state =|last exit code" || { [ -f "$plist" ] && echo "Listener is set up but not running." || echo "Listener is not installed."; }
    ;;
  *) echo "Usage: $0 install | remove | stop | start | status"; exit 2 ;;
esac
