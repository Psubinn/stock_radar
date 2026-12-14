#!/usr/bin/env bash
# Stock Radar 백엔드 실행 (Mac). 처음 실행하면 가상환경을 만들고 패키지를 설치합니다.
#   사용법: ./scripts/start-server.sh            (live 모드, .env 설정대로)
#           MODE=demo ./scripts/start-server.sh  (가짜 데이터로 화면 확인)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND="$ROOT/backend"
PORT="${PORT:-8001}"
cd "$BACKEND"

if [ ! -f .env ]; then
  echo "[!] backend/.env가 없습니다. .env.example을 복사해 만듭니다. LLM_API_KEY를 채워 주세요."
  cp .env.example .env
fi

# 1) 파이썬 가상환경과 패키지 (requirements.txt가 바뀌었을 때만 설치)
PY="$(command -v python3)"
if [ ! -d .venv ]; then
  echo "[*] 가상환경 생성 중…"
  "$PY" -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate
STAMP=".venv/.requirements.sha"
SUM="$(shasum requirements.txt | cut -d' ' -f1)"
if [ ! -f "$STAMP" ] || [ "$(cat "$STAMP")" != "$SUM" ]; then
  echo "[*] 패키지 설치 중… (처음 한 번은 1~2분 걸립니다)"
  pip install -q --upgrade pip
  pip install -q -r requirements.txt
  echo "$SUM" > "$STAMP"
fi

# 2) Kiro Gateway 상태 확인 (꺼져 있어도 서버는 뜨고, 뉴스는 키워드로 분류됩니다)
# 환경변수로 넘어온 값이 우선 (한 번에 켜기가 게이트웨이 포트를 정해서 넘겨줌)
if [ -z "${LLM_BASE_URL:-}" ]; then
  LLM_BASE_URL="$(grep -E '^LLM_BASE_URL=' .env | cut -d= -f2- || true)"
fi
LLM_BASE_URL="${LLM_BASE_URL:-http://localhost:8000}"
export LLM_BASE_URL
# Kiro Gateway인지까지 확인 (다른 프로그램이 8000번을 쓰고 있으면 404가 남)
if curl -fsS -m 3 "$LLM_BASE_URL/health" 2>/dev/null | grep -qi "status\|ok\|healthy"; then
  echo "[ok] Kiro Gateway 응답 확인: $LLM_BASE_URL"
else
  echo "[!] Kiro Gateway($LLM_BASE_URL)가 응답하지 않습니다. 뉴스는 키워드 방식으로 분류됩니다."
  echo "    gateway 폴더에서 'python main.py' 또는 'docker compose up -d'로 먼저 실행하세요."
  echo "    8000번 포트를 다른 프로그램이 쓰고 있는지 확인: lsof -nP -iTCP:8000 -sTCP:LISTEN"
fi

# 3) 아이폰 앱 설정 화면에 넣을 주소 안내
IP="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || echo '확인 필요')"
echo ""
echo "======================================================"
echo "  아이폰 앱 > 설정 > 서버 주소:  http://$IP:$PORT"
echo "  API 문서(이 Mac에서):          http://localhost:$PORT/docs"
echo "======================================================"
echo ""

# caffeinate -i: 서버가 켜져 있는 동안 Mac이 유휴 상태로 잠들지 않게 함 (화면은 꺼져도 됨)
if command -v caffeinate >/dev/null 2>&1; then
  exec caffeinate -i uvicorn app.main:app --host 0.0.0.0 --port "$PORT"
fi
exec uvicorn app.main:app --host 0.0.0.0 --port "$PORT"
