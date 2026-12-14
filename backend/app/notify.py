"""디스코드 웹후크 알림.

보내는 알림
  - 신규 추천: 이번 분석에서 새로 기준 점수를 넘은 종목
  - 추천 해제: 직전 분석까지 추천이었는데 기준 아래로 내려간 종목
  - 중요 뉴스: 영향도 3이고 호재·악재가 뚜렷한 새 기사
  - 손절가 도달: 모의 포트폴리오 보유 종목이 제안 손절가 이하로 내려감
  - 일일 요약: 매일 정해진 시각(기본 08:30 KST)에 추천 목록과 모의 포트폴리오 요약

같은 알림은 alerts_sent 테이블로 한 번만 보냅니다.
웹후크 주소는 비밀번호와 같습니다. .env에만 두고 코드·채팅에 붙여넣지 마세요.

테스트: python -m app.notify test
"""
from __future__ import annotations

import logging
import sys
import time
from datetime import datetime, timedelta, timezone

import httpx

from . import db
from .config import settings

log = logging.getLogger(__name__)

RED, BLUE, GRAY, AMBER = 0xDC2626, 0x2563EB, 0x6B7280, 0xD97706
FOOTER = {"text": "Stock Radar · 학습·참고용, 투자 권유 아님"}
MAX_NEWS_PER_RUN = 5


def enabled() -> bool:
    return bool(settings.discord_enabled and settings.discord_webhook_url)


def send(embeds: list[dict], content: str | None = None) -> bool:
    """embed 10개씩 나눠 전송. 429(속도 제한)는 안내된 시간만큼 기다렸다가 1번 재시도."""
    if not enabled():
        return False
    ok = True
    for i in range(0, max(len(embeds), 1), 10):
        payload = {"username": "Stock Radar", "embeds": embeds[i:i + 10]}
        if content and i == 0:
            payload["content"] = content
        for attempt in range(2):
            try:
                r = httpx.post(settings.discord_webhook_url, params={"wait": "true"}, json=payload, timeout=15)
            except Exception as e:
                log.warning("디스코드 전송 실패: %s", e)
                ok = False
                break
            if r.status_code == 429 and attempt == 0:
                time.sleep(min(float(r.json().get("retry_after", 1)), 10))
                continue
            if r.status_code >= 400:
                log.warning("디스코드 전송 실패 HTTP %s: %s", r.status_code, r.text[:200])
                ok = False
            break
    return ok


def _once(conn, key: str) -> bool:
    """처음 보는 key면 기록하고 True."""
    cur = conn.execute("INSERT OR IGNORE INTO alerts_sent(key, sent_at) VALUES(?, ?)", (key, db.utcnow_iso()))
    return cur.rowcount == 1


def _price(v: float, currency: str) -> str:
    return f"₩{v:,.0f}" if currency == "KRW" else f"${v:,.2f}"


def _krw(v: float) -> str:
    return f"₩{v:,.0f}"


def _rec_embed(r: dict) -> dict:
    p = r["position"]
    fields = [
        {"name": "점수", "value": f"**{r['score']:.0f}**", "inline": True},
        {"name": "현재가", "value": _price(r["metrics"]["price"], r["currency"]), "inline": True},
        {"name": "20일", "value": f"{r['metrics']['r20'] * 100:+.1f}%", "inline": True},
    ]
    if p.get("shares", 0) > 0:
        fields += [
            {"name": "제안 비중", "value": f"{p['shares']:,}주 · {_krw(p['amount_krw'])} (원금의 {p['weight_pct']}%)", "inline": False},
            {"name": "손절가", "value": f"{_price(p['stop_price'], r['currency'])} ({p['stop_pct']}%)", "inline": True},
            {"name": "손절 시 최대 손실", "value": _krw(p["max_loss_krw"]), "inline": True},
        ]
    return {
        "title": f"📈 신규 추천 · {r['name']} ({r['symbol']})",
        "description": "\n".join(f"• {x}" for x in r["reasons"][:4]),
        "color": RED, "fields": fields, "footer": FOOTER,
    }


def _exit_embed(r: dict) -> dict:
    return {
        "title": f"🔻 추천 해제 · {r['name']} ({r['symbol']})",
        "description": f"점수가 {r['score']:.0f}점으로 기준({settings.recommend_threshold:.0f}) 아래로 내려갔습니다.\n"
                       + "\n".join(f"• {x}" for x in r["reasons"][:3]),
        "color": BLUE, "footer": FOOTER,
    }


def _news_embed(n: dict) -> dict:
    a = n["analysis"]
    good = a["sentiment"] > 0
    embed = {
        "title": f"{'🟥 호재' if good else '🟦 악재'} · {n['name']} · {n['title'][:200]}",
        "description": f"{a.get('reason', '')}\n영향도 {a['impact']} · {n.get('source', '')}",
        "color": RED if good else BLUE, "footer": FOOTER,
    }
    if (n.get("url") or "").startswith("http"):
        embed["url"] = n["url"]
    return embed


def _stop_embed(pos: dict, price: float) -> dict:
    return {
        "title": f"⚠️ 손절가 도달 · {pos['name']} ({pos['symbol']})",
        "description": f"현재가 {_price(price, pos['currency'])} ≤ 손절가 {_price(pos['stop_price'], pos['currency'])}\n"
                       f"모의 보유 {pos['shares']:g}주, 매수가 {_price(pos['entry_price'], pos['currency'])} "
                       f"({(price / pos['entry_price'] - 1) * 100:+.1f}%)",
        "color": AMBER, "footer": FOOTER,
    }


def _is_big_news(a: dict | None) -> bool:
    return bool(a and a.get("relevant", True)
                and a.get("impact", 1) >= settings.notify_news_min_impact
                and abs(a.get("sentiment", 0)) >= settings.notify_news_min_sentiment)


def _trades_embed(trades: list[dict]) -> dict:
    lines = []
    for t in trades[:20]:
        icon = "🟥 매수" if t["side"] == "BUY" else "🟦 매도"
        pnl = f" · 손익 {_krw(t['pnl_krw'])}" if t.get("pnl_krw") is not None else ""
        lines.append(f"{icon} **{t['name']}** {t['shares']:g}주 @ {_price(t['price'], t['currency'])} "
                     f"({_krw(t['amount_krw'])}){pnl}\n　└ {t['reason']}")
    return {"title": f"🤖 자동 모의투자 체결 {len(trades)}건", "description": "\n".join(lines)[:4000],
            "color": 0x7C3AED, "footer": FOOTER}


def after_run(conn, results: list[dict], prev_recommended: set[str], new_news: list[dict],
              auto_trades: list[dict] | None = None) -> int:
    """분석 1회가 끝난 뒤 보낼 알림을 모아서 전송. 보낸 embed 수 반환."""
    if not enabled():
        return 0
    today = results[0]["run_at"][:10] if results else db.utcnow_iso()[:10]
    embeds: list[dict] = []

    for r in results:
        if r["recommended"] and r["symbol"] not in prev_recommended and _once(conn, f"rec:{r['symbol']}:{today}"):
            embeds.append(_rec_embed(r))
        elif (settings.notify_exit and not r["recommended"] and r["symbol"] in prev_recommended
              and _once(conn, f"exit:{r['symbol']}:{today}")):
            embeds.append(_exit_embed(r))

    # 중요 뉴스: 최근 12시간 기사만, 한 번에 최대 5건 (첫 실행 때 과거 기사 폭주 방지)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=12)
    big = [n for n in new_news if _is_big_news(n.get("analysis"))
           and datetime.fromisoformat(n["published_at"]) >= cutoff]
    big.sort(key=lambda n: abs(n["analysis"]["sentiment"]) * n["analysis"]["impact"], reverse=True)
    for n in big[:MAX_NEWS_PER_RUN]:
        if _once(conn, f"news:{n['id']}"):
            embeds.append(_news_embed(n))

    # 손절가 도달 (모의 포트폴리오)
    prices = {r["symbol"]: r["metrics"]["price"] for r in results}
    for pos in conn.execute("SELECT * FROM paper_positions WHERE closed_at IS NULL AND stop_price IS NOT NULL"):
        pos = dict(pos)
        cur = prices.get(pos["symbol"])
        if cur is not None and cur <= pos["stop_price"] and _once(conn, f"stop:{pos['id']}"):
            embeds.append(_stop_embed(pos, cur))

    if auto_trades:
        embeds.insert(0, _auto_trades_with_balance(conn, auto_trades, results))

    if embeds:
        send(embeds)
    return len(embeds)


def _auto_trades_with_balance(conn, trades: list[dict], results: list[dict]) -> dict:
    from .auto import valuation
    from .pipeline import STATUS
    e = _trades_embed(trades)
    prices = {r["symbol"]: r["metrics"]["price"] for r in results}
    v = valuation(conn, prices, STATUS.get("fx_usdkrw") or 1400.0)
    ret = (v["equity_krw"] / v["start_capital_krw"] - 1) * 100
    e["fields"] = [
        {"name": "평가금액", "value": f"{_krw(v['equity_krw'])} ({ret:+.2f}%)", "inline": True},
        {"name": "현금", "value": _krw(v["cash_krw"]), "inline": True},
    ]
    return e


def daily_summary() -> bool:
    """추천 목록과 모의 포트폴리오 요약 1건."""
    if not enabled():
        return False
    from .pipeline import STATUS, latest_scores
    from .portfolio import portfolio_summary

    scores = latest_scores()
    if not scores:
        return send([{"title": "📊 Stock Radar 일일 요약", "description": "아직 분석 결과가 없습니다.",
                      "color": GRAY, "footer": FOOTER}])
    recs = [s for s in scores if s["recommended"]]
    lines = []
    for s in recs[:10]:
        p = s["position"]
        size = f" · 제안 {p['shares']:,}주 ({p['weight_pct']}%)" if p.get("shares", 0) > 0 else ""
        lines.append(f"**{s['score']:.0f}** {s['name']} ({s['symbol']}) {_price(s['metrics']['price'], s['currency'])}{size}")
    top_other = [s for s in scores if not s["recommended"]][:3]
    pf = portfolio_summary()
    embeds = [_auto_summary_embed(scores)]
    embed = {
        "title": "📊 Stock Radar 일일 요약",
        "description": ("**추천 종목**\n" + "\n".join(lines)) if lines else "기준 점수를 넘은 종목이 없습니다.",
        "color": RED if recs else GRAY,
        "fields": [
            {"name": "관찰 중 (기준 미달 상위)", "value": "\n".join(f"{s['score']:.0f} {s['name']}" for s in top_other) or "-", "inline": False},
            {"name": "수동 모의 포트폴리오", "value": f"{_krw(pf['equity_krw'])} ({pf['return_pct']:+.2f}%) · 보유 {len(pf['open'])}종목", "inline": False},
            {"name": "뉴스 분류", "value": "LLM" if STATUS.get("llm_used") else "키워드", "inline": True},
        ],
        "footer": FOOTER,
    }
    return send(embeds + [embed])


def _fmt_row(label: str, row: dict | None) -> str:
    if not row:
        return f"{label}: -"
    return f"{label}: {row['return_pct']:+.2f}% ({_krw(row['change_krw'])}) · MDD {row['mdd_pct']:.1f}% · 거래 {row['trades']}"


def _auto_summary_embed(scores: list[dict], now: datetime | None = None) -> dict:
    """자동 모의투자 계좌 요약 + 기간 수익률. 월요일엔 지난주, 1일엔 지난달, 1월 1일엔 작년 결산 추가."""
    from zoneinfo import ZoneInfo

    from . import auto
    from .pipeline import STATUS

    kst_now = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(settings.timezone))
    s = auto.summary({x["symbol"]: x["metrics"]["price"] for x in scores}, STATUS.get("fx_usdkrw") or 1400.0)
    pr = auto.period_returns(now)
    lines = [_fmt_row(k, v) for k, v in pr.items()]

    closing = []
    def last_of(period: str, key: str):
        rows = auto.history(period)["rows"]
        prev = [r for r in rows if r["period"] < key]
        return prev[-1] if prev else None
    if kst_now.weekday() == 0:
        r = last_of("week", auto._period_key(kst_now.isoformat(), "week"))
        if r: closing.append(_fmt_row(f"📅 지난주 {r['period']}", r))
    if kst_now.day == 1:
        r = last_of("month", kst_now.strftime("%Y-%m"))
        if r: closing.append(_fmt_row(f"📅 지난달 {r['period']}", r))
    if kst_now.month == 1 and kst_now.day == 1:
        r = last_of("year", kst_now.strftime("%Y"))
        if r: closing.append(_fmt_row(f"🎆 작년 {r['period']}", r))

    held = "\n".join(f"{p['name']} {p['shares']:g}주 · {p['pnl_pct']:+.1f}% · 비중 {p['weight_pct']}%"
                      for p in s["positions"]) or "보유 종목 없음"
    fields = [
        {"name": "기간 수익률", "value": "\n".join(lines), "inline": False},
        {"name": f"보유 ({len(s['positions'])})", "value": held[:1000], "inline": False},
        {"name": "누적", "value": f"실현손익 {_krw(s['realized_krw'])} · 청산 {s['closed_count']}건"
                                  + (f" · 승률 {s['win_rate_pct']}%" if s["win_rate_pct"] is not None else ""), "inline": False},
    ]
    if closing:
        fields.insert(0, {"name": "결산", "value": "\n".join(closing), "inline": False})
    return {
        "title": f"🤖 자동 모의투자 · {_krw(s['equity_krw'])} ({s['return_pct']:+.2f}%)",
        "description": f"시작 {_krw(s['start_capital_krw'])} · 현금 {_krw(s['cash_krw'])} · 주식 {_krw(s['market_value_krw'])}",
        "color": RED if s["return_pct"] >= 0 else BLUE, "fields": fields, "footer": FOOTER,
    }


def send_test() -> bool:
    return send([{"title": "✅ Stock Radar 연결 테스트",
                  "description": "이 채널로 알림이 옵니다: 신규 추천, 추천 해제, 중요 뉴스, 손절가 도달, 일일 요약",
                  "color": 0x059669, "footer": FOOTER}])


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    cmd = sys.argv[1] if len(sys.argv) > 1 else "test"
    if not enabled():
        print("DISCORD_WEBHOOK_URL이 .env에 없습니다.")
        sys.exit(1)
    db.init_db()
    ok = send_test() if cmd == "test" else daily_summary()
    print("전송 성공" if ok else "전송 실패 (로그 확인)")
    sys.exit(0 if ok else 1)
