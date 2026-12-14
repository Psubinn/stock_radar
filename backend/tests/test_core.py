import os
from datetime import datetime, timedelta, timezone

os.environ["MODE"] = "demo"

import pytest
from fastapi.testclient import TestClient

from app import db
from app.config import settings
from app.data.prices import fetch_history
from app.llm.analyzer import _sanitize, keyword_classify
from app.scoring import news_signal, price_signals
from app.sizing import apply_exposure_cap, suggest_position

USER = dict(db.DEFAULT_USER_SETTINGS)


def test_keyword_classify_kr_en():
    assert keyword_classify("삼성전자, 분기 실적 시장 예상치 상회", "KR")["sentiment"] > 0
    assert keyword_classify("Tesla faces regulatory probe", "US")["sentiment"] < 0
    assert keyword_classify("주가 보합", "KR")["sentiment"] == 0


def test_sanitize_clamps_llm_output():
    out = _sanitize({"sentiment": 5, "impact": 9, "event_type": "hack", "relevant": True})
    assert out["sentiment"] == 1.0 and out["impact"] == 3 and out["event_type"] == "other"


def test_news_signal_decays_with_age():
    now = datetime.now(timezone.utc)
    a = {"relevant": True, "sentiment": 1.0, "impact": 3}
    fresh, _ = news_signal([{"title": "x", "published_at": now.isoformat(), "analysis": a}], now)
    old, _ = news_signal([{"title": "x", "published_at": (now - timedelta(days=5)).isoformat(), "analysis": a}], now)
    assert fresh > old > 0


def test_price_signals_range():
    ps = price_signals(fetch_history("AAPL"))
    for k in ("momentum", "volume", "trend"):
        assert -1 <= ps[k] <= 1
    assert ps["atr"] > 0


def test_sizing_respects_risk_budget_and_cap():
    p = suggest_position(price=100.0, atr_value=2.0, currency="USD", fx_usdkrw=1400,
                         score=90, threshold=60, user=USER)
    risk_budget = USER["capital_krw"] * USER["risk_per_trade_pct"] / 100
    assert p["shares"] > 0
    assert p["max_loss_krw"] <= risk_budget + 1
    assert p["weight_pct"] <= USER["max_position_pct"] + 0.01
    assert p["stop_price"] == pytest.approx(96.0)


def test_sizing_below_threshold_is_zero():
    p = suggest_position(price=50000, atr_value=1000, currency="KRW", fx_usdkrw=1400,
                         score=55, threshold=60, user=USER)
    assert p["shares"] == 0 and p["note"] == "기준 점수 미달"


def test_exposure_cap():
    user = {**USER, "max_total_exposure_pct": 20}
    ps = [{"shares": 10, "amount_krw": 1_500_000, "max_loss_krw": 100_000, "weight_pct": 15} for _ in range(3)]
    apply_exposure_cap(ps, user)
    assert sum(p["amount_krw"] for p in ps) <= 2_000_000


def test_api_end_to_end_demo(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "t.db")
    monkeypatch.setattr(settings, "mode", "demo")
    from app.main import app
    from app.pipeline import run_once

    import time
    from app.pipeline import STATUS

    with TestClient(app) as c:
        time.sleep(0.2)
        while STATUS["running"]:  # 서버 시작 시 자동 실행이 끝날 때까지 대기
            time.sleep(0.1)
        run_once()
        r = c.get("/api/recommendations").json()
        assert len(r["items"]) == 10
        sym = r["items"][0]["symbol"]
        d = c.get(f"/api/stocks/{sym}").json()
        assert d["news"] and len(d["closes"]) == 60
        assert c.get("/api/news").json()["items"]

        s = c.put("/api/settings", json={"capital_krw": 20_000_000}).json()
        assert s["capital_krw"] == 20_000_000
        assert c.put("/api/settings", json={"risk_per_trade_pct": 50}).status_code == 422

        o = c.post("/api/portfolio/open", json={"symbol": sym, "shares": 3})
        assert o.status_code == 200
        pf = c.get("/api/portfolio").json()
        assert len(pf["open"]) == 1
        assert c.post(f"/api/portfolio/{o.json()['id']}/close").status_code == 200
        assert len(c.get("/api/portfolio").json()["closed"]) == 1
        assert "count" in c.get("/api/track").json()


def test_openai_compatible_gateway(monkeypatch):
    """Kiro Gateway(OpenAI 호환) 응답에 코드블록이 섞여도 파싱되는지."""
    from app.llm import analyzer

    captured = {}

    class R:
        def raise_for_status(self): pass
        def json(self):
            content = ('```json\n{"items": [{"index": 0, "relevant": true, "sentiment": -0.7, '
                       '"impact": 3, "event_type": "regulation", "reason": "규제 리스크"}]}\n```')
            return {"choices": [{"message": {"content": content}}]}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured.update(url=url, headers=headers, body=json)
        return R()

    monkeypatch.setattr(analyzer.settings, "llm_base_url", "http://localhost:8000/")
    monkeypatch.setattr(analyzer.settings, "llm_api_key", "test-key")
    monkeypatch.setattr(analyzer.httpx, "post", fake_post)
    out = analyzer.analyze_headlines("Tesla", "US", ["Tesla faces probe"], use_llm=True)
    assert captured["url"] == "http://localhost:8000/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer test-key"
    assert captured["body"]["model"] == analyzer.settings.llm_model
    assert out[0]["method"] == "llm" and out[0]["sentiment"] == -0.7 and out[0]["event_type"] == "regulation"


def test_gateway_failure_falls_back_to_keywords(monkeypatch):
    from app.llm import analyzer

    def boom(*a, **k):
        raise analyzer.httpx.ConnectError("refused")

    monkeypatch.setattr(analyzer.httpx, "post", boom)
    out = analyzer.analyze_headlines("Apple", "US", ["Apple beats earnings estimates"], use_llm=True)
    assert out[0]["method"] == "keyword" and out[0]["sentiment"] > 0


def test_discord_notifications(tmp_path, monkeypatch):
    """신규 추천 알림 → 같은 날 재실행 시 중복 없음 → 손절가 도달 알림 → 일일 요약."""
    from app import notify, pipeline

    monkeypatch.setattr(settings, "db_path", tmp_path / "n.db")
    monkeypatch.setattr(settings, "mode", "demo")
    monkeypatch.setattr(settings, "discord_webhook_url", "https://discord.test/webhook")
    sent = []

    class R:
        status_code = 204
        text = ""
        def json(self): return {}

    def fake_post(url, params=None, json=None, timeout=None):
        sent.append(json)
        return R()

    monkeypatch.setattr(notify.httpx, "post", fake_post)

    pipeline.run_once()
    recs = [s for s in pipeline.latest_scores() if s["recommended"]]
    titles = [e["title"] for p in sent for e in p["embeds"]]
    assert recs, "데모 데이터에 추천 종목이 있어야 함"
    assert sum("신규 추천" in t for t in titles) == len(recs)
    assert all(len(p["embeds"]) <= 10 for p in sent)

    sent.clear()
    pipeline.run_once()                       # 같은 날 재실행: 중복 알림 없음
    assert sent == []

    # 손절가를 현재가보다 높게 잡은 모의 포지션 → 손절 알림 1회
    s0 = pipeline.latest_scores()[0]
    with db.connect() as conn:
        conn.execute("INSERT INTO paper_positions(symbol, name, market, currency, shares, entry_price, stop_price, opened_at) "
                     "VALUES(?,?,?,?,?,?,?,?)", (s0["symbol"], s0["name"], s0["market"], s0["currency"], 1,
                                                 s0["metrics"]["price"] * 1.2, s0["metrics"]["price"] * 1.1, db.utcnow_iso()))
    pipeline.run_once()
    assert any("손절가 도달" in e["title"] for p in sent for e in p["embeds"])
    sent.clear()
    pipeline.run_once()
    assert not any("손절가 도달" in e["title"] for p in sent for e in p["embeds"])

    sent.clear()
    assert notify.daily_summary() is True
    titles = [e["title"] for e in sent[0]["embeds"]]
    assert any("일일 요약" in t for t in titles) and any("자동 모의투자" in t for t in titles)


def test_big_news_filter():
    from app.notify import _is_big_news
    assert _is_big_news({"relevant": True, "impact": 3, "sentiment": -0.8})
    assert not _is_big_news({"relevant": True, "impact": 2, "sentiment": 0.9})
    assert not _is_big_news({"relevant": False, "impact": 3, "sentiment": 0.9})
    assert not _is_big_news(None)


def test_notify_disabled_without_webhook(monkeypatch):
    from app import notify
    monkeypatch.setattr(settings, "discord_webhook_url", "")
    assert notify.enabled() is False and notify.send_test() is False


def test_llm_circuit_breaker(monkeypatch):
    """첫 호출이 실패하면 같은 분석 안에서는 더 부르지 않음."""
    from app.llm import analyzer
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise analyzer.httpx.ReadTimeout("timeout")

    monkeypatch.setattr(analyzer, "_failed_this_run", False)
    monkeypatch.setattr(analyzer.httpx, "post", boom)
    titles = [f"Apple news {i}" for i in range(25)]   # 10개씩 3번 배치
    out = analyzer.analyze_headlines("Apple", "US", titles, use_llm=True)
    assert len(calls) == 1 and len(out) == 25 and all(o["method"] == "keyword" for o in out)
    out2 = analyzer.analyze_headlines("Tesla", "US", ["Tesla beats"], use_llm=True)
    assert len(calls) == 1 and out2[0]["method"] == "keyword"


def test_tick_runs_after_sleep_and_sends_summary_once(tmp_path, monkeypatch):
    """Mac이 잠들었다 깨어나도 벽시계 기준으로 밀린 분석과 일일 요약을 1번만 실행."""
    from datetime import datetime, timedelta, timezone
    from app import main
    monkeypatch.setattr(settings, "db_path", tmp_path / "t.db")
    monkeypatch.setattr(settings, "discord_webhook_url", "https://discord.test/x")
    monkeypatch.setattr(settings, "daily_summary_time", "08:30")
    db.init_db()
    runs, summaries = [], []
    monkeypatch.setattr(main, "run_once", lambda: (runs.append(1), main.STATUS.update(last_run_at=db.utcnow_iso())))
    monkeypatch.setattr(main.notify, "daily_summary", lambda: summaries.append(1))
    now = datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc)          # 09:00 KST
    main.STATUS.update(running=False, last_run_at=(now - timedelta(minutes=100)).isoformat())  # 100분 잠듦
    assert main.tick(now) == "run+summary"
    main.STATUS["last_run_at"] = now.isoformat()
    assert main.tick(now + timedelta(minutes=5)) is None            # 30분 안 됨, 요약은 이미 보냄
    assert main.tick(now + timedelta(minutes=31)) == "run"
    assert len(runs) == 2 and len(summaries) == 1
