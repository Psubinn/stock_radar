#!/usr/bin/env bash
# Mac에 로그인하면 Stock Radar 백엔드가 자동으로 켜지도록 등록/해제합니다 (launchd).
#   등록:  ./scripts/autostart.sh install
#   해제:  ./scripts/autostart.sh uninstall
#   상태:  ./scripts/autostart.sh status
# 로그: ~/Library/Logs/stock-radar.log
set -euo pipefail

LABEL="com.rf1696.stockradar.server"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG="$HOME/Library/Logs/stock-radar.log"

case "${1:-}" in
  install)
    mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
    # launchd는 PATH가 짧아서, 지금 터미널의 PATH를 그대로 넘겨줍니다 (python3, curl 위치)
    cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>$ROOT/scripts/start-server.sh</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>$PATH</string></dict>
  <key>WorkingDirectory</key><string>$ROOT/backend</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
EOF
    launchctl unload "$PLIST" 2>/dev/null || true
    launchctl load "$PLIST"
    echo "[ok] 자동 실행 등록 완료. 로그: $LOG"
    echo "     처음 등록 직후에는 패키지 설치 때문에 1~2분 뒤에 켜질 수 있습니다."
    ;;
  uninstall)
    launchctl unload "$PLIST" 2>/dev/null || true
    rm -f "$PLIST"
    echo "[ok] 자동 실행 해제 완료"
    ;;
  status)
    if launchctl list | grep -q "$LABEL"; then echo "등록됨"; launchctl list | grep "$LABEL"; else echo "등록 안 됨"; fi
    curl -fsS -m 3 http://localhost:8001/api/health && echo "" || echo "서버 응답 없음"
    ;;
  *)
    echo "사용법: $0 {install|uninstall|status}"
    exit 1
    ;;
esac
