#!/bin/bash
# backend/.env의 DISCORD_WEBHOOK_URL로 테스트 메시지와 일일 요약을 보냅니다.
cd "$(dirname "$0")/backend" || exit 1
PY=".venv/bin/python"; [ -x "$PY" ] || PY="python3"
"$PY" -m app.notify test && "$PY" -m app.notify summary
echo ""; echo "디스코드 채널을 확인하세요. 실패하면 .env의 DISCORD_WEBHOOK_URL을 확인하세요."
read -n 1 -s -r -p "아무 키나 누르면 닫힙니다…"
