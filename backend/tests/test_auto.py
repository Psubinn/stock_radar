import os
from datetime import datetime, timezone

os.environ["MODE"] = "demo"

import pytest

from app import auto, db
from app.config import settings

USER = dict(db.DEFAULT_USER_SETTINGS)


def R(symbol, score, price, atr=None, market="KR", recommended=None):
    atr = atr if atr is not None else price * 0.02
    return {"symbol": symbol, "name": symbol, "market": market, "currency": "KRW" if market == "KR" else "USD",
            "score": score, "recommended": score >= settings.recommend_threshold if recommended is None else recommended,
            "metrics": {"price": price, "atr": atr}, "position": {"stop_price": price - 2 * atr}}


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "a.db")
    monkeypatch.setattr(settings, "mode", "demo")
    monkeypatch.setattr(settings, "auto_capital_krw", 5_000_000)
    db.init_db()
    with db.connect() as c:
        yield c


def ts(day, hour=10):
    return datetime(2026, 12, day, hour - 9, 0, tzinfo=timezone.utc).isoformat()  # KST hour


def test_market_hours(monkeypatch):
    monkeypatch.setattr(settings, "mode", "live")
    kst_open = datetime(2026, 12, 3, 1, 0, tzinfo=timezone.utc)      # 목 10:00 KST
    kst_closed = datetime(2026, 12, 3, 8, 0, tzinfo=timezone.utc)    # 목 17:00 KST
    sat = datetime(2026, 12, 5, 1, 0, tzinfo=timezone.utc)
    ny_open = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)      # 목 10:00 뉴욕
    assert auto.market_open("KR", kst_open) and not auto.market_open("KR", kst_closed)
    assert not auto.market_open("KR", sat)
    assert auto.market_open("US", ny_open) and not auto.market_open("US", kst_open)


def test_buy_respects_risk_cash_and_fees(conn):
    trades = auto.step(conn, [R("A", 80, 50_000), R("B", 55, 30_000)], 1400, USER, ts(1))
    assert [t["symbol"] for t in trades] == ["A"]            # 추천만 매수
    t = trades[0]
    v = auto.valuation(conn, {"A": 50_000}, 1400)
    assert v["cash_krw"] == pytest.approx(5_000_000 - t["amount_krw"] - t["fee_krw"], abs=1)
    risk = 5_000_000 * USER["risk_per_trade_pct"] / 100
    assert t["shares"] * 2 * 1000 <= risk + 1                 # 손절폭 × 수량 ≤ 1회 허용 손실
    assert t["amount_krw"] <= 5_000_000 * USER["max_position_pct"] / 100 + 1


def test_trailing_stop_then_stop_loss_and_cooldown(conn):
    auto.step(conn, [R("A", 80, 50_000)], 1400, USER, ts(1))
    stop0 = conn.execute("SELECT stop_price FROM auto_positions").fetchone()[0]
    auto.step(conn, [R("A", 80, 60_000)], 1400, USER, ts(1, 11))   # 상승 → 손절가 상향
    stop1 = conn.execute("SELECT stop_price FROM auto_positions").fetchone()[0]
    assert stop1 > stop0
    trades = auto.step(conn, [R("A", 80, stop1 - 1)], 1400, USER, ts(1, 12))
    assert trades[0]["side"] == "SELL" and "손절" in trades[0]["reason"]
    # 매도 직후 같은 종목은 24시간 재매수 안 함
    assert auto.step(conn, [R("A", 90, 50_000)], 1400, USER, ts(1, 13)) == []
    assert auto.step(conn, [R("A", 90, 50_000)], 1400, USER, ts(2, 14))[0]["side"] == "BUY"


def test_score_drop_exit_and_pnl(conn):
    auto.step(conn, [R("A", 80, 50_000)], 1400, USER, ts(1))
    trades = auto.step(conn, [R("A", 45, 52_000)], 1400, USER, ts(2))
    t = trades[0]
    assert t["side"] == "SELL" and "점수 하락" in t["reason"]
    pos = dict(conn.execute("SELECT * FROM auto_positions").fetchone())
    assert pos["pnl_krw"] == pytest.approx(pos["proceeds_krw"] - pos["cost_krw"])
    assert t["fee_krw"] > 0                                   # 수수료 + 매도세


def test_us_stock_uses_fx_and_exposure_cap(conn):
    user = {**USER, "max_total_exposure_pct": 20}
    rs = [R(f"S{i}", 90, 100.0, atr=1.0, market="US") for i in range(5)]
    auto.step(conn, rs, 1400, user, ts(1))
    v = auto.valuation(conn, {r["symbol"]: 100.0 for r in rs}, 1400)
    assert v["market_value_krw"] <= 5_000_000 * 0.20 + 1
    p = conn.execute("SELECT entry_fx FROM auto_positions").fetchone()[0]
    assert p == 1400


def test_history_periods(conn):
    auto.step(conn, [R("A", 80, 50_000)], 1400, USER, ts(1))     # 화
    auto.step(conn, [R("A", 80, 55_000)], 1400, USER, ts(2))     # 수
    auto.step(conn, [R("A", 80, 53_000)], 1400, USER, ts(8))     # 다음 주 화
    conn.commit()  # 실제 파이프라인은 with 블록 종료 시 커밋
    day = auto.history("day")
    assert [r["period"] for r in day["rows"]] == ["2026-12-01", "2026-12-02", "2026-12-08"]
    assert day["rows"][1]["return_pct"] > 0 and day["rows"][2]["return_pct"] < 0
    assert day["rows"][1]["start_krw"] == day["rows"][0]["end_krw"]
    week = auto.history("week")
    assert len(week["rows"]) == 2 and week["rows"][0]["period"].startswith("2026-W49")
    month = auto.history("month")
    assert len(month["rows"]) == 1 and month["rows"][0]["trades"] == 1
    assert auto.history("year")["rows"][0]["period"] == "2026"
    assert day["mdd_all_pct"] <= 0


def test_api_and_dashboard(tmp_path, monkeypatch):
    import time
    from fastapi.testclient import TestClient
    monkeypatch.setattr(settings, "db_path", tmp_path / "api.db")
    monkeypatch.setattr(settings, "mode", "demo")
    monkeypatch.setattr(settings, "discord_webhook_url", "")
    from app.main import app
    from app.pipeline import STATUS, run_once
    with TestClient(app) as c:
        time.sleep(0.2)
        while STATUS["running"]:
            time.sleep(0.1)
        run_once()
        s = c.get("/api/auto/summary").json()
        assert s["start_capital_krw"] == 5_000_000
        assert s["positions"], "데모 추천 종목을 자동 매수했어야 함"
        assert c.get("/api/auto/trades").json()["items"]
        for p in ("day", "week", "month", "year"):
            assert c.get(f"/api/auto/history?period={p}").json()["rows"]
        assert c.get("/api/auto/history?period=hour").status_code == 400
        assert c.get("/api/auto/curve").json()["items"]
        assert "자동 모의투자" in c.get("/dashboard").text
        assert c.post("/api/auto/reset").status_code == 400
        assert c.post("/api/auto/reset?confirm=RESET").json()["reset"]
        assert c.get("/api/auto/summary").json()["positions"] == []
