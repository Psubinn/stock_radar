"""수집 → 분석 → 점수 → 비중 → 저장을 한 번 실행합니다."""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone

from . import auto, db, notify
from .config import settings
from .data.news import fetch_news
from .data.prices import fetch_history, fetch_usdkrw
from .llm.analyzer import analyze_headlines, llm_available
from .scoring import composite, explain, news_signal, price_signals
from .sizing import apply_exposure_cap, suggest_position

log = logging.getLogger(__name__)
_lock = threading.Lock()

STATUS: dict = {"last_run_at": None, "running": False, "llm_used": False, "errors": [], "fx_usdkrw": None}


def load_watchlist() -> list[dict]:
    with open(settings.watchlist_path, encoding="utf-8") as f:
        return json.load(f)["tickers"]


def save_watchlist(tickers: list[dict]) -> None:
    with open(settings.watchlist_path, "w", encoding="utf-8") as f:
        json.dump({"tickers": tickers}, f, ensure_ascii=False, indent=2)


def _store_and_analyze_news(conn, ticker: dict, use_llm: bool) -> list[dict]:
    """새 기사만 분류해서 저장하고, 새 기사 목록(분류 결과 포함)을 돌려줍니다."""
    items = fetch_news(ticker)
    known = {r["id"] for r in conn.execute(
        "SELECT id FROM news WHERE symbol=? AND analysis_json IS NOT NULL", (ticker["symbol"],))}
    new_items = [it for it in items if it["id"] not in known]
    if not new_items:
        return []
    analyses = analyze_headlines(ticker["name"], ticker["market"], [it["title"] for it in new_items], use_llm)
    now = db.utcnow_iso()
    for it, a in zip(new_items, analyses):
        conn.execute(
            "INSERT OR REPLACE INTO news(id, symbol, title, url, source, published_at, fetched_at, analysis_json) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (it["id"], ticker["symbol"], it["title"], it["url"], it["source"], it["published_at"], now,
             json.dumps(a, ensure_ascii=False)),
        )
    return [{**it, "analysis": a, "name": ticker["name"], "symbol": ticker["symbol"]}
            for it, a in zip(new_items, analyses)]


def recent_news(conn, symbol: str, days: int | None = None) -> list[dict]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days or settings.news_lookback_days)).isoformat()
    rows = conn.execute(
        "SELECT * FROM news WHERE symbol=? AND published_at>=? ORDER BY published_at DESC", (symbol, cutoff))
    return [{**dict(r), "analysis": json.loads(r["analysis_json"]) if r["analysis_json"] else None} for r in rows]


def run_once() -> dict:
    if not _lock.acquire(blocking=False):
        return {"skipped": "이미 실행 중"}
    STATUS["running"] = True
    errors: list[str] = []
    try:
        db.init_db()
        user = db.get_user_settings()
        fx = fetch_usdkrw()
        use_llm = llm_available()
        run_at = db.utcnow_iso()
        results = []
        new_news: list[dict] = []

        with db.connect() as conn:
            prev = conn.execute("SELECT MAX(run_at) AS m FROM scores").fetchone()["m"]
            prev_recommended = set()
            if prev:
                for row in conn.execute("SELECT symbol, payload_json FROM scores WHERE run_at=?", (prev,)):
                    if json.loads(row["payload_json"]).get("recommended"):
                        prev_recommended.add(row["symbol"])

            for t in load_watchlist():
                currency = "KRW" if t["market"] == "KR" else "USD"
                try:
                    new_news += _store_and_analyze_news(conn, t, use_llm)
                except Exception as e:
                    errors.append(f"{t['symbol']} 뉴스: {e}")
                news = recent_news(conn, t["symbol"])
                ns, contribs = news_signal(news)

                df = fetch_history(t["symbol"])
                ps = price_signals(df)
                if ps is None:
                    errors.append(f"{t['symbol']} 시세 부족")
                    continue
                score = composite(ns, ps)
                pos = suggest_position(price=ps["price"], atr_value=ps["atr"], currency=currency,
                                       fx_usdkrw=fx, score=score, threshold=settings.recommend_threshold,
                                       user=user)
                results.append({
                    "symbol": t["symbol"], "name": t["name"], "market": t["market"], "currency": currency,
                    "score": score, "recommended": score >= settings.recommend_threshold,
                    "signals": {"news": round(ns, 3), "momentum": round(ps["momentum"], 3),
                                "volume": round(ps["volume"], 3), "trend": ps["trend"]},
                    "metrics": {k: round(ps[k], 4) for k in ("price", "r5", "r20", "r60", "ma20", "ma60",
                                                              "vol_ratio", "atr")},
                    "reasons": explain(ns, ps, contribs),
                    "top_news": contribs[:5],
                    "news_count": len(news),
                    "position": pos,
                    "closes": [round(float(x), 4) for x in df["Close"].tail(60)],
                    "run_at": run_at,
                })

            recommended = [r["position"] for r in results if r["recommended"] and r["position"]["shares"] > 0]
            apply_exposure_cap(recommended, user)

            today = run_at[:10]
            for r in results:
                conn.execute("INSERT OR REPLACE INTO scores(run_at, symbol, payload_json) VALUES(?,?,?)",
                             (run_at, r["symbol"], json.dumps(r, ensure_ascii=False)))
                if r["recommended"]:
                    exists = conn.execute(
                        "SELECT 1 FROM recommendations WHERE symbol=? AND substr(created_at,1,10)=?",
                        (r["symbol"], today)).fetchone()
                    if not exists:
                        conn.execute(
                            "INSERT INTO recommendations(created_at, symbol, score, price, currency) VALUES(?,?,?,?,?)",
                            (run_at, r["symbol"], r["score"], r["metrics"]["price"], r["currency"]))

            auto_trades: list[dict] = []
            try:
                auto_trades = auto.step(conn, results, fx, user, run_at)
            except Exception as e:
                log.exception("자동 모의투자 오류")
                errors.append(f"자동투자: {e}")

            try:
                sent = notify.after_run(conn, results, prev_recommended, new_news, auto_trades)
                if sent:
                    log.info("디스코드 알림 %d건 전송", sent)
            except Exception as e:
                errors.append(f"알림: {e}")

        STATUS.update(last_run_at=run_at, llm_used=use_llm, errors=errors, fx_usdkrw=fx)
        log.info("실행 완료: %d종목, LLM=%s, 오류 %d건", len(results), use_llm, len(errors))
        return {"run_at": run_at, "count": len(results), "llm_used": use_llm, "errors": errors,
                "auto_trades": len(auto_trades)}
    finally:
        STATUS["running"] = False
        _lock.release()


def latest_scores() -> list[dict]:
    with db.connect() as conn:
        row = conn.execute("SELECT MAX(run_at) AS m FROM scores").fetchone()
        if not row or not row["m"]:
            return []
        rows = conn.execute("SELECT payload_json FROM scores WHERE run_at=?", (row["m"],))
        out = [json.loads(r["payload_json"]) for r in rows]
    out.sort(key=lambda x: x["score"], reverse=True)
    return out
