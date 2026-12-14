#!/bin/bash
# 자동 모의투자 추이 대시보드를 브라우저로 엽니다 (백엔드가 켜져 있어야 함)
if curl -fsS -m 2 http://localhost:8001/api/health >/dev/null 2>&1; then
  open "http://localhost:8001/dashboard"
else
  echo "백엔드가 꺼져 있습니다. '▶ 한 번에 켜기'를 먼저 실행하세요."
  read -n 1 -s -r -p "아무 키나 누르면 닫힙니다…"
fi
