#!/bin/bash
# Kiro Gateway → Stock Radar 백엔드 → 대시보드 순서로 한 번에 켭니다.
ROOT="$(cd "$(dirname "$0")" && pwd)"
GATEWAY="$ROOT/../gateway"
LOG="$HOME/Library/Logs/stock-radar.log"
GLOG="$HOME/Library/Logs/kiro-gateway.log"
mkdir -p "$HOME/Library/Logs"

ok()   { echo "  ✅ $1"; }
warn() { echo "  ⚠️  $1"; }
is_gateway() { curl -fsS -m 3 "http://localhost:${1:-8000}/health" 2>/dev/null | grep -q healthy; }
port_busy() { lsof -nP -iTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1; }

ensure_docker() {
  command -v docker >/dev/null 2>&1 || return 1
  docker info >/dev/null 2>&1 && return 0
  echo "  Docker Desktop을 켜는 중…"
  open -a Docker 2>/dev/null
  for i in $(seq 1 45); do docker info >/dev/null 2>&1 && return 0; sleep 2; done
  return 1
}

echo ""
echo "━━━━━━━━━━ 1/3  Kiro Gateway ━━━━━━━━━━"
GW_PORT=""
if is_gateway 8000; then GW_PORT=8000; ok "이미 켜져 있습니다 (8000번)"
elif is_gateway 8002; then GW_PORT=8002; ok "이미 켜져 있습니다 (8002번)"
else
  if port_busy 8000; then
    PID="$(lsof -nP -iTCP:8000 -sTCP:LISTEN 2>/dev/null | awk 'NR==2{print $2}')"
    CMD="$(ps -p "$PID" -o command= 2>/dev/null)"
    if echo "$CMD" | grep -q "http.server"; then
      # 폴더가 사라져 아무 파일도 내보내지 않는 임시 파일 서버(python -m http.server)만 정리
      echo "  8000번의 임시 파일 서버를 끕니다: $CMD (PID $PID)"
      echo "  (띄운 위치: $(lsof -a -p "$PID" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p'))"
      kill "$PID" 2>/dev/null; sleep 2
      port_busy 8000 && { kill -9 "$PID" 2>/dev/null; sleep 1; }
    fi
  fi
  if port_busy 8000; then
    PID="$(lsof -nP -iTCP:8000 -sTCP:LISTEN 2>/dev/null | awk 'NR==2{print $2}')"
    echo "  8000번은 다른 프로그램이 쓰고 있어서 그대로 두고, 게이트웨이를 8002번으로 띄웁니다."
    echo "  (8000번 사용 중: $(ps -p "$PID" -o command= 2>/dev/null | cut -c1-80))"
    GW_PORT=8002
  else
    GW_PORT=8000
  fi
  if ensure_docker; then
    if [ "$GW_PORT" = "8000" ]; then
      (cd "$GATEWAY" && docker compose up -d) >> "$GLOG" 2>&1
    else
      # 게이트웨이 원본 파일은 건드리지 않고, 포트만 바꾼 임시 설정으로 실행
      TMP_COMPOSE="$(mktemp -t kiro-compose).yml"
      sed 's/"8000:8000"/"8002:8000"/' "$GATEWAY/docker-compose.yml" > "$TMP_COMPOSE"
      docker compose -f "$TMP_COMPOSE" --project-directory "$GATEWAY" up -d >> "$GLOG" 2>&1
      rm -f "$TMP_COMPOSE"
    fi
  else
    warn "Docker를 쓸 수 없어 게이트웨이를 켜지 못했습니다. Docker Desktop을 켠 뒤 다시 실행하세요."
  fi
  for i in $(seq 1 30); do is_gateway "$GW_PORT" && break; sleep 2; done
  if is_gateway "$GW_PORT"; then ok "켜졌습니다 (${GW_PORT}번)"
  else warn "게이트웨이가 응답하지 않습니다. 뉴스는 키워드 방식으로 분석됩니다 (로그: $GLOG)"; fi
fi
export LLM_BASE_URL="http://localhost:${GW_PORT:-8000}"

echo ""
echo "━━━━━━━━━━ 2/3  Stock Radar 백엔드 ━━━━━━━━━━"
if curl -fsS -m 2 http://localhost:8001/api/health >/dev/null 2>&1; then
  echo "  예전 서버를 끄고 최신 코드로 다시 시작합니다…"
  pkill -f "uvicorn app.main:app"; sleep 2
fi
echo "  시작 중… (처음이면 패키지 설치로 1~2분 걸립니다)"
nohup /bin/bash "$ROOT/scripts/start-server.sh" >> "$LOG" 2>&1 &
for i in $(seq 1 90); do curl -fsS -m 2 http://localhost:8001/api/health >/dev/null 2>&1 && break; sleep 2; done
if curl -fsS -m 2 http://localhost:8001/api/health >/dev/null 2>&1; then
  ok "켜졌습니다 (30분마다 자동 분석·모의투자)"
else
  warn "백엔드가 켜지지 않았습니다. 아래 로그를 캡처해서 Claude에게 보내주세요:"
  tail -20 "$LOG"
fi

echo ""
echo "━━━━━━━━━━ 3/3  대시보드 ━━━━━━━━━━"
sleep 3
open "http://localhost:8001/dashboard" && ok "브라우저에서 열었습니다"
echo ""
echo "이 창은 닫아도 됩니다. 백엔드는 계속 돌아갑니다."
echo "끌 때는 'Stock Radar 끄기'를 실행하세요."
