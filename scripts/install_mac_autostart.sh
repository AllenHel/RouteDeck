#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PLIST_DIR="$HOME/Library/LaunchAgents"
PLIST_PATH="$PLIST_DIR/com.routedeck.agent.plist"
LEGACY_PLIST_PATH="$PLIST_DIR/com.aryproxymax.agent.plist"

if [[ "${1:-}" == "--uninstall" ]]; then
  launchctl unload "$PLIST_PATH" >/dev/null 2>&1 || true
  launchctl unload "$LEGACY_PLIST_PATH" >/dev/null 2>&1 || true
  rm -f "$PLIST_PATH" "$LEGACY_PLIST_PATH"
  echo "已卸载 RouteDeck macOS 开机自启配置：$PLIST_PATH"
  exit 0
fi

launchctl unload "$LEGACY_PLIST_PATH" >/dev/null 2>&1 || true
rm -f "$LEGACY_PLIST_PATH"

mkdir -p "$PLIST_DIR" "$ROOT_DIR/logs"

cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.routedeck.agent</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${ROOT_DIR}/scripts/start_mac.sh</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${ROOT_DIR}</string>
  <key>RunAtLoad</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${ROOT_DIR}/logs/launchd.log</string>
  <key>StandardErrorPath</key>
  <string>${ROOT_DIR}/logs/launchd.log</string>
</dict>
</plist>
EOF

launchctl unload "$PLIST_PATH" >/dev/null 2>&1 || true
launchctl load "$PLIST_PATH"
echo "已安装并启用 macOS 开机自启：$PLIST_PATH"
echo "如需卸载，请运行：bash scripts/install_mac_autostart.sh --uninstall"
