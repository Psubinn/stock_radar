#!/bin/bash
pkill -f "uvicorn app.main:app" && echo "[ok] 백엔드 종료" || echo "백엔드가 켜져 있지 않습니다."
pkill -f "expo start" && echo "[ok] Expo 종료" || true
