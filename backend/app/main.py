"""FastAPI 서버 + 주기 실행 스케줄러.

실행: uvicorn app.main:app --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from . import auto, db, notify, portfolio
from .config import settings
from .pipeline import STATUS, latest_scores, load_watchlist, recent_news, run_once, save_watchlist

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("radar")

DISCLAIMER = "학습·참고용 분석 결과이며 투자 권유가 아닙니다. 투자 판단과 책임은 본인에게 있습니다."


def tick(now: datetime | None = None) -> str | None:
    """1분마다 실행. 벽시계 기준으로 '마지막 분석 후 N분 지났나', '오늘 요약 보냈나'를 확인.

    Mac이 잠들면 타이머가 같이 멈추기 때문에(잠든 시간만큼 밀림), 고정 간격 대신
    깨어난 직후 1분 안에 밀린 분석·요약을 실행하도록 이렇게 확인합니다.
    """
    now = now or datetime.now(timezone.utc)
    did = None
    last = STATUS.get("last_run_at")
    if not STATUS.get("running") and (
            last is None or now - datetime.fromisoformat(last) >= timedelta(minutes=settings.refresh_minutes)):
        run_once()
        did = "run"
    if settings.daily_summary_time and notify.enabled():
        local = now.astimezone(ZoneInfo(settings.timezone))
        hh, mm = (int(x) for x in settings.daily_summary_time.split(":"))
        if (local.hour, local.minute) >= (hh, mm):
            with db.connect() as conn:
                first = conn.execute("INSERT OR IGNORE INTO alerts_sent(key, sent_at) VALUES(?, ?)",
                                     (f"summary:{local.date()}", db.utcnow_iso())).rowcount == 1
            if first:
                notify.daily_summary()
                did = (did or "") + "+summary"
    return did


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    if settings.daily_summary_time:
        # 서버를 켠 시각이 이미 요약 시각을 지났다면 오늘 요약은 건너뜀 (켤 때마다 요약이 오는 것 방지)
        local = datetime.now(timezone.utc).astimezone(ZoneInfo(settings.timezone))
        hh, mm = (int(x) for x in settings.daily_summary_time.split(":"))
        if (local.hour, local.minute) >= (hh, mm):
            with db.connect() as conn:
                conn.execute("INSERT OR IGNORE INTO alerts_sent(key, sent_at) VALUES(?, ?)",
                             (f"summary:{local.date()}", db.utcnow_iso()))
    scheduler = BackgroundScheduler(job_defaults={"coalesce": True, "misfire_grace_time": None, "max_instances": 1})
    scheduler.add_job(tick, "interval", minutes=1, id="tick")
    scheduler.start()
    threading.Thread(target=run_once, daemon=True).start()  # 시작하자마자 1회 실행
    log.info("시작: mode=%s, 주기=%d분, 디스코드 알림=%s", settings.mode, settings.refresh_minutes,
             "켜짐" if notify.enabled() else "꺼짐(DISCORD_WEBHOOK_URL 없음)")
    yield
    scheduler.shutdown(wait=False)


app = FastAPI(title="Stock Radar", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


def auth(x_api_key: str | None = Header(default=None)):
    if settings.api_token and x_api_key != settings.api_token:
        raise HTTPException(status_code=401, detail="API 키가 올바르지 않습니다.")


# ---------- 상태 ----------
@app.get("/api/health")
def health():
    return {"ok": True, "mode": settings.mode, "auth_required": bool(settings.api_token)}


@app.get("/api/status", dependencies=[Depends(auth)])
def status():
    return {**STATUS, "mode": settings.mode, "refresh_minutes": settings.refresh_minutes,
            "threshold": settings.recommend_threshold, "llm_model": settings.llm_model,
            "disclaimer": DISCLAIMER}


@app.post("/api/refresh", dependencies=[Depends(auth)])
def refresh(bg: BackgroundTasks):
    if STATUS["running"]:
        return {"started": False, "message": "이미 실행 중입니다."}
    bg.add_task(run_once)
    return {"started": True}


@app.post("/api/notify/test", dependencies=[Depends(auth)])
def notify_test():
    if not notify.enabled():
        raise HTTPException(400, "DISCORD_WEBHOOK_URL이 설정되지 않았습니다.")
    return {"sent": notify.send_test()}


@app.post("/api/notify/summary", dependencies=[Depends(auth)])
def notify_summary():
    if not notify.enabled():
        raise HTTPException(400, "DISCORD_WEBHOOK_URL이 설정되지 않았습니다.")
    return {"sent": notify.daily_summary()}


# ---------- 자동 모의투자 ----------
def _prices() -> dict[str, float]:
    return {s["symbol"]: s["metrics"]["price"] for s in latest_scores()}


@app.get("/api/auto/summary", dependencies=[Depends(auth)])
def auto_summary():
    return {**auto.summary(_prices(), STATUS.get("fx_usdkrw") or 1400.0),
            "rules": {"exit_score": settings.auto_exit_score, "threshold": settings.recommend_threshold,
                      "cooldown_hours": settings.auto_rebuy_cooldown_hours},
            "last_run_at": STATUS.get("last_run_at"), "disclaimer": DISCLAIMER}


@app.get("/api/auto/trades", dependencies=[Depends(auth)])
def auto_trades(limit: int = 100):
    return {"items": auto.trades(limit)}


@app.get("/api/auto/history", dependencies=[Depends(auth)])
def auto_history(period: str = "day"):
    try:
        return auto.history(period)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/auto/curve", dependencies=[Depends(auth)])
def auto_curve():
    return {"items": auto.equity_curve()}


@app.post("/api/auto/reset", dependencies=[Depends(auth)])
def auto_reset(confirm: str = "", capital: float | None = None):
    if confirm != "RESET":
        raise HTTPException(400, "기록이 모두 지워집니다. confirm=RESET 을 붙여서 호출하세요.")
    auto.reset(capital)
    return {"reset": True}


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard():
    return (Path(__file__).parent / "dashboard.html").read_text(encoding="utf-8")


# ---------- 추천·종목 ----------
@app.get("/api/recommendations", dependencies=[Depends(auth)])
def recommendations(market: str | None = None, only_recommended: bool = False):
    items = latest_scores()
    if market in ("KR", "US"):
        items = [i for i in items if i["market"] == market]
    if only_recommended:
        items = [i for i in items if i["recommended"]]
    slim = [{k: v for k, v in i.items() if k not in ("closes", "top_news")} for i in items]
    return {"items": slim, "status": STATUS, "disclaimer": DISCLAIMER}


@app.get("/api/stocks/{symbol}", dependencies=[Depends(auth)])
def stock_detail(symbol: str):
    item = next((i for i in latest_scores() if i["symbol"] == symbol), None)
    if not item:
        raise HTTPException(404, "분석 결과가 없습니다.")
    with db.connect() as conn:
        news = recent_news(conn, symbol)
    return {**item, "news": news, "disclaimer": DISCLAIMER}


@app.get("/api/news", dependencies=[Depends(auth)])
def news_feed(limit: int = 100):
    names = {t["symbol"]: t["name"] for t in load_watchlist()}
    out = []
    with db.connect() as conn:
        for sym in names:
            for n in recent_news(conn, sym):
                n["name"] = names[sym]
                n.pop("analysis_json", None)
                out.append(n)
    out.sort(key=lambda x: x["published_at"], reverse=True)
    return {"items": out[:limit]}


# ---------- 관심 종목 ----------
class TickerIn(BaseModel):
    symbol: str = Field(min_length=1, max_length=20)
    name: str = Field(min_length=1, max_length=50)
    market: str = Field(pattern="^(KR|US)$")
    query: str | None = None


@app.get("/api/watchlist", dependencies=[Depends(auth)])
def get_watchlist():
    return {"tickers": load_watchlist()}


@app.post("/api/watchlist", dependencies=[Depends(auth)])
def add_ticker(t: TickerIn):
    tickers = load_watchlist()
    if any(x["symbol"] == t.symbol for x in tickers):
        raise HTTPException(400, "이미 있는 종목입니다.")
    tickers.append(t.model_dump(exclude_none=True))
    save_watchlist(tickers)
    return {"tickers": tickers}


@app.delete("/api/watchlist/{symbol}", dependencies=[Depends(auth)])
def remove_ticker(symbol: str):
    tickers = [x for x in load_watchlist() if x["symbol"] != symbol]
    save_watchlist(tickers)
    return {"tickers": tickers}


# ---------- 사용자 설정 ----------
class SettingsIn(BaseModel):
    capital_krw: float | None = Field(default=None, gt=0)
    risk_per_trade_pct: float | None = Field(default=None, gt=0, le=10)
    max_position_pct: float | None = Field(default=None, gt=0, le=100)
    max_total_exposure_pct: float | None = Field(default=None, gt=0, le=100)
    atr_stop_multiple: float | None = Field(default=None, gt=0, le=10)


@app.get("/api/settings", dependencies=[Depends(auth)])
def get_settings():
    return db.get_user_settings()


@app.put("/api/settings", dependencies=[Depends(auth)])
def put_settings(s: SettingsIn, bg: BackgroundTasks):
    out = db.update_user_settings(s.model_dump(exclude_none=True))
    bg.add_task(run_once)  # 비중 재계산
    return out


# ---------- 모의 포트폴리오 ----------
class OpenIn(BaseModel):
    symbol: str
    shares: float = Field(gt=0)
    note: str | None = None


@app.get("/api/portfolio", dependencies=[Depends(auth)])
def get_portfolio():
    return portfolio.portfolio_summary()


@app.post("/api/portfolio/open", dependencies=[Depends(auth)])
def open_pos(body: OpenIn):
    try:
        return portfolio.open_position(body.symbol, body.shares, body.note)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/portfolio/{pos_id}/close", dependencies=[Depends(auth)])
def close_pos(pos_id: int):
    try:
        return portfolio.close_position(pos_id)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/track", dependencies=[Depends(auth)])
def track():
    return portfolio.track_record()
