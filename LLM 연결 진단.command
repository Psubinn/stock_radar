#!/bin/bash
# Kiro Gateway로 실제 LLM 호출이 되는지 모델별로 확인합니다. (키는 화면에 출력하지 않음)
cd "$(dirname "$0")/backend" || exit 1
KEY="$(grep -E '^LLM_API_KEY=' .env | cut -d= -f2-)"
BASE="${LLM_BASE_URL:-$(grep -E '^LLM_BASE_URL=' .env | cut -d= -f2-)}"; BASE="${BASE:-http://localhost:8000}"
mask() { sed -E "s/${KEY//\//\\/}/<KEY>/g"; }

echo "게이트웨이: $BASE"
echo ""
echo "── 1. 상태 ──"
curl -sS -m 5 "$BASE/health" | mask; echo ""
echo ""
echo "── 2. 사용 가능한 모델 목록 ──"
curl -sS -m 15 -H "Authorization: Bearer $KEY" "$BASE/v1/models" \
  | python3 -c "import sys,json
try:
  d=json.load(sys.stdin); print(', '.join(m['id'] for m in d.get('data',[])) or d)
except Exception as e: print('응답 해석 실패:', e)" 2>&1 | mask
echo ""
echo "── 3. 설정된 모델 실제 호출 (최대 60초) ──"
M="${LLM_MODEL:-$(grep -E '^LLM_MODEL=' .env | cut -d= -f2-)}"
M="${M:-gpt-6.2-astra}"
START=$(date +%s)
RES="$(curl -sS -m 60 -w '\nHTTP %{http_code}' -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d "{\"model\":\"$M\",\"messages\":[{\"role\":\"user\",\"content\":\"한 단어로만 답해: 안녕\"}],\"max_tokens\":20,\"stream\":false}" \
  "$BASE/v1/chat/completions" 2>&1 | mask)"
CODE="$(echo "$RES" | tail -1)"; BODY="$(echo "$RES" | sed '$d' | tr '\n' ' ' | cut -c1-300)"
echo "[$M] $CODE ($(( $(date +%s) - START ))초) $BODY"
echo ""
echo "── 4. 게이트웨이 최근 오류 ──"
docker logs kiro-gateway --since 5m 2>&1 | grep -E "ERROR|403|401|Access|denied|Invalid|profile" | tail -12 | mask
echo ""
echo "이 창 전체를 캡처해서 Claude에게 보내주세요."
read -n 1 -s -r -p "아무 키나 누르면 닫힙니다…"
