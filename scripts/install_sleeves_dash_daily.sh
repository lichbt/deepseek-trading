#!/usr/bin/env bash
# Install a daily 06:00 LaunchAgent that rebuilds reports/passed_sleeves.html.
#
#   ./scripts/install_sleeves_dash_daily.sh      # then: launchctl print gui/$(id -u)/com.lich.sleevesdash
#
# Run this ON THE MAC, from the checkout that owns the research DB — the
# dashboard reads pipeline.db, so ds81 cannot render it. The repo path is baked
# in from this script's own location, so a moved/renamed checkout just re-runs it.
#
# 06:00 wall-clock (StartCalendarInterval), not StartInterval: "new sleeves
# found" is a daily research output, so a fixed morning time is the point. If the
# Mac is asleep at 06:00, launchd runs the job once on wake.
#
# The job is the same command a human runs by hand
# (`scripts/sync_passed_dashboard.sh`), which already:
#   - scp's ds81:/srv/ctrader/data/pipeline.db to reports/book_snapshot.db
#   - merges the research DB, the book DB and the code DB into the page
# Review marks live in the browser, so regenerating never loses them.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
LABEL=com.lich.sleevesdash
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$REPO/.paper-trading-logs"

mkdir -p "$HOME/Library/LaunchAgents" "$LOG"

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>

    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>$REPO/scripts/sync_passed_dashboard.sh</string>
    </array>

    <key>WorkingDirectory</key>
    <string>$REPO</string>

    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key>
        <integer>6</integer>
        <key>Minute</key>
        <integer>0</integer>
    </dict>

    <key>EnvironmentVariables</key>
    <dict>
        <key>HOME</key>
        <string>$HOME</string>
        <key>PATH</key>
        <string>$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    </dict>

    <key>StandardOutPath</key>
    <string>$LOG/sleeves_dash.log</string>
    <key>StandardErrorPath</key>
    <string>$LOG/sleeves_dash.log</string>

    <key>RunAtLoad</key>
    <false/>
</dict>
</plist>
EOF

# Re-bootstrap rather than `load`: bootstrap fails on an already-loaded label.
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
# Prove it runs now instead of waiting for 06:00. The log lands in $LOG.
launchctl kickstart -k "gui/$(id -u)/$LABEL"

echo "installed $LABEL -> $PLIST"
echo "daily 06:00; log: $LOG/sleeves_dash.log"
echo "page:  $REPO/reports/passed_sleeves.html"
