"""자동 모의투자: 시스템 판단대로 가상 계좌(기본 ₩5,000,000)를 직접 운용합니다.

분석이 끝날 때마다(기본 30분) step()이 실행됩니다.
  1) 매도: 손절가 이하 / 점수가 매도 기준(기본 50) 미만
  2) 손절가 끌어올리기(추적 손절): 가격이 오르면 손절가 = max(기존, 현재가 - ATR × 배수)
  3) 매수: 추천 종목 중 미보유·재매수 대기(24시간) 아님 → 점수 높은 순으로
     리스크 기반 수량(sizing.suggest_position, 계좌 평가금액 기준)만큼, 현금·전체 비중 한도 안에서
  4) 잔고 스냅샷 기록 → 일·주·월·년 추이 계산

매매는 해당 시장 정규장 시간에만 합니다(국내 09:00~15:30 KST, 미국 09:30~16:00 뉴욕 시간, 평일).
공휴일은 고려하지 않으며, 체결가는 분석 시점의 시세(지연 가능)입니다.
모든 금액은 원화로 관리하고, 미국 주식은 거래 시점 환율로 환산합니다. 실제 주문은 하지 않습니다.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from . import db
from .config import settings
from .sizing import suggest_position

log = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
NY = ZoneInfo("America/New_York")

SCHEMA = """
CREATE TABLE IF NOT EXISTS auto_account (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    start_capital_krw REAL NOT NULL,
    cash_krw REAL NOT NULL,
    started_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS auto_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL, name TEXT, market TEXT, currency TEXT NOT NULL,
    shares REAL NOT NULL,
    entry_price REAL NOT NULL, entry_fx REAL NOT NULL, cost_krw REAL NOT NULL,
    stop_price REAL NOT NULL, entry_score REAL,
    opened_at TEXT NOT NULL,
    closed_at TEXT, exit_price REAL, exit_fx REAL, proceeds_krw REAL, pnl_krw REAL, exit_reason TEXT
);
CREATE TABLE IF NOT EXISTS auto_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL, position_id INTEGER, symbol TEXT NOT NULL, name TEXT, side TEXT NOT NULL,
    shares REAL NOT NULL, price REAL NOT NULL, currency TEXT NOT NULL, fx REAL NOT NULL,
    amount_krw REAL NOT NULL, fee_krw REAL NOT NULL, pnl_krw REAL, reason TEXT
);
CREATE TABLE IF NOT EXISTS auto_snapshots (
    ts TEXT PRIMARY KEY,
    cash_krw REAL NOT NULL, market_value_krw REAL NOT NULL, equity_krw REAL NOT NULL,
    positions INTEGER NOT NULL
);
"""


# ---------------- 시장 시간 ----------------
def market_open(market: str, now: datetime | None = None) -> bool:
    if settings.mode == "demo" or settings.auto_ignore_market_hours:
        return True
    now = now or datetime.now(timezone.utc)
    if market == "KR":
        t = now.astimezone(KST)
        return t.weekday() < 5 and time(9, 0) <= t.time() <= time(15, 30)
    t = now.astimezone(NY)
    return t.weekday() < 5 and time(9, 30) <= t.time() <= time(16, 0)


# ---------------- 비용 ----------------
def fee_rate(market: str) -> float:
    return settings.auto_kr_fee_rate if market == "KR" else settings.auto_us_fee_rate


def buy_fee(amount_krw: float, market: str) -> float:
    return amount_krw * fee_rate(market)


def sell_fee(amount_krw: float, market: str) -> float:
    tax = settings.auto_kr_sell_tax if market == "KR" else 0.0
    return amount_krw * (fee_rate(market) + tax)


# ---------------- 계좌 ----------------
def init(conn) -> dict:
    conn.executescript(SCHEMA)
    row = conn.execute("SELECT * FROM auto_account WHERE id=1").fetchone()
    if row is None:
        conn.execute("INSERT INTO auto_account(id, start_capital_krw, cash_krw, started_at) VALUES(1, ?, ?, ?)",
                     (settings.auto_capital_krw, settings.auto_capital_krw, db.utcnow_iso()))
        row = conn.execute("SELECT * FROM auto_account WHERE id=1").fetchone()
    return dict(row)


def _open_positions(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM auto_positions WHERE closed_at IS NULL ORDER BY opened_at")]


def _fx_for(currency: str, fx: float) -> float:
    return fx if currency == "USD" else 1.0


def valuation(conn, prices: dict[str, float], fx: float) -> dict:
    acct = init(conn)
    mv = 0.0
    for p in _open_positions(conn):
        price = prices.get(p["symbol"], p["entry_price"])
        mv += p["shares"] * price * _fx_for(p["currency"], fx)
    return {"cash_krw": acct["cash_krw"], "market_value_krw": mv, "equity_krw": acct["cash_krw"] + mv,
            "start_capital_krw": acct["start_capital_krw"], "started_at": acct["started_at"]}


def _set_cash(conn, cash: float) -> None:
    conn.execute("UPDATE auto_account SET cash_krw=? WHERE id=1", (cash,))


def _sell(conn, pos: dict, price: float, fx: float, reason: str, ts: str) -> dict:
    k = _fx_for(pos["currency"], fx)
    gross = pos["shares"] * price * k
    fee = sell_fee(gross, pos["market"])
    proceeds = gross - fee
    pnl = proceeds - pos["cost_krw"]
    conn.execute("UPDATE auto_positions SET closed_at=?, exit_price=?, exit_fx=?, proceeds_krw=?, pnl_krw=?, exit_reason=? "
                 "WHERE id=?", (ts, price, k, proceeds, pnl, reason, pos["id"]))
    cash = conn.execute("SELECT cash_krw FROM auto_account WHERE id=1").fetchone()["cash_krw"]
    _set_cash(conn, cash + proceeds)
    trade = {"ts": ts, "position_id": pos["id"], "symbol": pos["symbol"], "name": pos["name"], "side": "SELL",
             "shares": pos["shares"], "price": price, "currency": pos["currency"], "fx": k,
             "amount_krw": round(gross), "fee_krw": round(fee), "pnl_krw": round(pnl), "reason": reason}
    _insert_trade(conn, trade)
    return trade


def _buy(conn, r: dict, shares: int, fx: float, ts: str) -> dict:
    price, cur = r["metrics"]["price"], r["currency"]
    k = _fx_for(cur, fx)
    gross = shares * price * k
    fee = buy_fee(gross, r["market"])
    stop = r["position"]["stop_price"]
    cur_id = conn.execute(
        "INSERT INTO auto_positions(symbol, name, market, currency, shares, entry_price, entry_fx, cost_krw, stop_price, "
        "entry_score, opened_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (r["symbol"], r["name"], r["market"], cur, shares, price, k, gross + fee, stop, r["score"], ts)).lastrowid
    cash = conn.execute("SELECT cash_krw FROM auto_account WHERE id=1").fetchone()["cash_krw"]
    _set_cash(conn, cash - gross - fee)
    trade = {"ts": ts, "position_id": cur_id, "symbol": r["symbol"], "name": r["name"], "side": "BUY",
             "shares": shares, "price": price, "currency": cur, "fx": k, "amount_krw": round(gross),
             "fee_krw": round(fee), "pnl_krw": None,
             "reason": f"점수 {r['score']:.0f} · 손절 {(f'₩{stop:,.0f}' if cur == 'KRW' else f'${stop:,.2f}')}"}
    _insert_trade(conn, trade)
    return trade


def _insert_trade(conn, t: dict) -> None:
    conn.execute("INSERT INTO auto_trades(ts, position_id, symbol, name, side, shares, price, currency, fx, amount_krw, "
                 "fee_krw, pnl_krw, reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (t["ts"], t["position_id"], t["symbol"], t["name"], t["side"], t["shares"], t["price"], t["currency"],
                  t["fx"], t["amount_krw"], t["fee_krw"], t["pnl_krw"], t["reason"]))


# ---------------- 한 번 실행 ----------------
def step(conn, results: list[dict], fx: float, user: dict, ts: str | None = None) -> list[dict]:
    """분석 결과(results)를 보고 매매. 체결된 거래 목록을 반환."""
    if not settings.auto_enabled:
        return []
    ts = ts or db.utcnow_iso()
    now = datetime.fromisoformat(ts)
    init(conn)
    by_sym = {r["symbol"]: r for r in results}
    prices = {r["symbol"]: r["metrics"]["price"] for r in results}
    trades: list[dict] = []

    # 1) 매도 + 추적 손절
    for pos in _open_positions(conn):
        r = by_sym.get(pos["symbol"])
        if r is None:  # 관심 종목에서 빠진 종목: 마지막 가격을 모르면 다음 실행까지 보류
            continue
        if not market_open(pos["market"], now):
            continue
        price = r["metrics"]["price"]
        if price <= pos["stop_price"]:
            stop_txt = f"₩{pos['stop_price']:,.0f}" if pos["currency"] == "KRW" else f"${pos['stop_price']:,.2f}"
            trades.append(_sell(conn, pos, price, fx, f"손절가 도달 ({stop_txt})", ts))
        elif r["score"] < settings.auto_exit_score:
            trades.append(_sell(conn, pos, price, fx, f"점수 하락 ({r['score']:.0f} < {settings.auto_exit_score:.0f})", ts))
        else:
            new_stop = price - r["metrics"]["atr"] * float(user["atr_stop_multiple"])
            if new_stop > pos["stop_price"]:
                conn.execute("UPDATE auto_positions SET stop_price=? WHERE id=?", (round(new_stop, 4), pos["id"]))

    # 2) 매수
    held = {p["symbol"] for p in _open_positions(conn)}
    cooldown_from = (now - timedelta(hours=settings.auto_rebuy_cooldown_hours)).isoformat()
    recent_sold = {row["symbol"] for row in conn.execute(
        "SELECT symbol FROM auto_trades WHERE side='SELL' AND ts>=?", (cooldown_from,))}
    candidates = sorted((r for r in results if r["recommended"] and r["symbol"] not in held
                         and r["symbol"] not in recent_sold and market_open(r["market"], now)),
                        key=lambda r: r["score"], reverse=True)

    val = valuation(conn, prices, fx)
    equity = val["equity_krw"]
    sizing_user = {**user, "capital_krw": equity}
    max_exposure = equity * float(user["max_total_exposure_pct"]) / 100
    for r in candidates:
        val = valuation(conn, prices, fx)
        cash, invested = val["cash_krw"], val["market_value_krw"]
        pos = suggest_position(price=r["metrics"]["price"], atr_value=r["metrics"]["atr"], currency=r["currency"],
                               fx_usdkrw=fx, score=r["score"], threshold=settings.recommend_threshold,
                               user=sizing_user)
        shares = int(pos["shares"])
        unit = r["metrics"]["price"] * _fx_for(r["currency"], fx) * (1 + fee_rate(r["market"]))
        if unit <= 0:
            continue
        shares = min(shares, math.floor(cash / unit), math.floor(max(0.0, max_exposure - invested) / unit))
        if shares <= 0:
            continue
        r = {**r, "position": pos}
        trades.append(_buy(conn, r, shares, fx, ts))

    # 3) 스냅샷
    val = valuation(conn, prices, fx)
    conn.execute("INSERT OR REPLACE INTO auto_snapshots(ts, cash_krw, market_value_krw, equity_krw, positions) "
                 "VALUES(?,?,?,?,?)", (ts, val["cash_krw"], val["market_value_krw"], val["equity_krw"],
                                       len(_open_positions(conn))))
    if trades:
        log.info("자동 모의투자 체결 %d건, 평가금액 ₩%s", len(trades), f"{val['equity_krw']:,.0f}")
    return trades


# ---------------- 조회 ----------------
def summary(prices: dict[str, float], fx: float) -> dict:
    with db.connect() as conn:
        val = valuation(conn, prices, fx)
        positions = []
        for p in _open_positions(conn):
            k = _fx_for(p["currency"], fx)
            cur = prices.get(p["symbol"], p["entry_price"])
            value = p["shares"] * cur * k
            positions.append({**p, "current_price": cur, "value_krw": round(value),
                              "pnl_krw": round(value - p["cost_krw"]),
                              "pnl_pct": round((value / p["cost_krw"] - 1) * 100, 2) if p["cost_krw"] else 0,
                              "weight_pct": round(value / val["equity_krw"] * 100, 1) if val["equity_krw"] else 0})
        closed = [dict(r) for r in conn.execute(
            "SELECT pnl_krw FROM auto_positions WHERE closed_at IS NOT NULL")]
    wins = sum(1 for c in closed if (c["pnl_krw"] or 0) > 0)
    start = val["start_capital_krw"]
    return {
        **{k: round(v) if isinstance(v, float) else v for k, v in val.items()},
        "return_pct": round((val["equity_krw"] / start - 1) * 100, 2) if start else 0,
        "realized_krw": round(sum(c["pnl_krw"] or 0 for c in closed)),
        "closed_count": len(closed),
        "win_rate_pct": round(wins / len(closed) * 100, 1) if closed else None,
        "positions": positions,
        "fx_usdkrw": fx,
    }


def trades(limit: int = 100) -> list[dict]:
    with db.connect() as conn:
        init(conn)
        return [dict(r) for r in conn.execute("SELECT * FROM auto_trades ORDER BY ts DESC, id DESC LIMIT ?", (limit,))]


def _period_key(ts: str, period: str) -> str:
    d = datetime.fromisoformat(ts).astimezone(KST)
    if period == "day":
        return d.strftime("%Y-%m-%d")
    if period == "week":
        y, w, _ = d.isocalendar()
        monday = (d - timedelta(days=d.weekday())).strftime("%Y-%m-%d")
        return f"{y}-W{w:02d} ({monday}~)"
    if period == "month":
        return d.strftime("%Y-%m")
    return d.strftime("%Y")


def history(period: str = "day") -> dict:
    """기간별 시작/종료 평가금액, 수익률, 기간 내 최대낙폭(MDD), 매매 수, 실현손익."""
    if period not in ("day", "week", "month", "year"):
        raise ValueError("period는 day, week, month, year 중 하나")
    with db.connect() as conn:
        acct = init(conn)
        snaps = [dict(r) for r in conn.execute("SELECT ts, equity_krw FROM auto_snapshots ORDER BY ts")]
        trs = [dict(r) for r in conn.execute("SELECT ts, side, pnl_krw FROM auto_trades")]
    groups: dict[str, list[dict]] = {}
    for s in snaps:
        groups.setdefault(_period_key(s["ts"], period), []).append(s)
    tr_by: dict[str, list[dict]] = {}
    for t in trs:
        tr_by.setdefault(_period_key(t["ts"], period), []).append(t)

    rows, prev_end = [], acct["start_capital_krw"]
    peak_all = acct["start_capital_krw"]
    for key in sorted(groups):
        eq = [s["equity_krw"] for s in groups[key]]
        peak, mdd = prev_end, 0.0
        for e in eq:
            peak = max(peak, e)
            mdd = min(mdd, e / peak - 1)
        end = eq[-1]
        peak_all = max(peak_all, max(eq))
        tlist = tr_by.get(key, [])
        rows.append({
            "period": key, "start_krw": round(prev_end), "end_krw": round(end),
            "change_krw": round(end - prev_end), "return_pct": round((end / prev_end - 1) * 100, 2) if prev_end else 0,
            "cum_return_pct": round((end / acct["start_capital_krw"] - 1) * 100, 2),
            "mdd_pct": round(mdd * 100, 2), "high_krw": round(max(eq)), "low_krw": round(min(eq)),
            "trades": len(tlist), "realized_krw": round(sum(t["pnl_krw"] or 0 for t in tlist if t["side"] == "SELL")),
        })
        prev_end = end
    # 전체 기간 MDD
    peak, mdd_all = acct["start_capital_krw"], 0.0
    for s in snaps:
        peak = max(peak, s["equity_krw"])
        mdd_all = min(mdd_all, s["equity_krw"] / peak - 1)
    return {"period": period, "start_capital_krw": acct["start_capital_krw"], "started_at": acct["started_at"],
            "rows": rows, "mdd_all_pct": round(mdd_all * 100, 2)}


def equity_curve(limit: int = 2000) -> list[dict]:
    with db.connect() as conn:
        init(conn)
        rows = [dict(r) for r in conn.execute(
            "SELECT ts, equity_krw, cash_krw FROM auto_snapshots ORDER BY ts DESC LIMIT ?", (limit,))]
    return list(reversed(rows))


def period_returns(now: datetime | None = None) -> dict:
    """오늘/이번 주/이번 달/올해 수익률 (디스코드 요약용)."""
    now = (now or datetime.now(timezone.utc)).astimezone(KST)
    out = {}
    for period, label in (("day", "오늘"), ("week", "이번 주"), ("month", "이번 달"), ("year", "올해")):
        rows = history(period)["rows"]
        key = _period_key(now.isoformat(), period)
        row = next((r for r in rows if r["period"] == key), None)
        out[label] = row
    return out


def reset(capital: float | None = None) -> None:
    """자동 계좌를 처음부터 다시 시작 (기록 삭제)."""
    with db.connect() as conn:
        conn.executescript(SCHEMA)
        for t in ("auto_account", "auto_positions", "auto_trades", "auto_snapshots"):
            conn.execute(f"DELETE FROM {t}")
        cap = capital or settings.auto_capital_krw
        conn.execute("INSERT INTO auto_account(id, start_capital_krw, cash_krw, started_at) VALUES(1, ?, ?, ?)",
                     (cap, cap, db.utcnow_iso()))
