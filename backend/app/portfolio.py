"""모의 포트폴리오와 추천 성과 추적. 실제 주문은 하지 않습니다."""
from __future__ import annotations

from . import db
from .pipeline import STATUS, latest_scores


def _price_map() -> dict[str, dict]:
    return {s["symbol"]: s for s in latest_scores()}


def _fx() -> float:
    return STATUS.get("fx_usdkrw") or 1400.0


def open_position(symbol: str, shares: float, note: str | None = None) -> dict:
    s = _price_map().get(symbol)
    if not s:
        raise ValueError("최근 분석 결과에 없는 종목입니다. 새로고침 후 다시 시도하세요.")
    if shares <= 0:
        raise ValueError("수량은 0보다 커야 합니다.")
    with db.connect() as conn:
        cur = conn.execute(
            "INSERT INTO paper_positions(symbol, name, market, currency, shares, entry_price, stop_price, opened_at, note) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (symbol, s["name"], s["market"], s["currency"], shares, s["metrics"]["price"],
             s["position"]["stop_price"], db.utcnow_iso(), note),
        )
        return {"id": cur.lastrowid}


def close_position(pos_id: int) -> dict:
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM paper_positions WHERE id=? AND closed_at IS NULL", (pos_id,)).fetchone()
        if not row:
            raise ValueError("열린 포지션이 없습니다.")
        s = _price_map().get(row["symbol"])
        exit_price = s["metrics"]["price"] if s else row["entry_price"]
        conn.execute("UPDATE paper_positions SET closed_at=?, exit_price=? WHERE id=?",
                     (db.utcnow_iso(), exit_price, pos_id))
    return {"id": pos_id, "exit_price": exit_price}


def portfolio_summary() -> dict:
    prices, fx = _price_map(), _fx()
    user = db.get_user_settings()
    open_rows, closed_rows = [], []
    invested = market_value = realized = 0.0
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM paper_positions ORDER BY opened_at DESC")]
    for r in rows:
        k = fx if r["currency"] == "USD" else 1.0
        if r["closed_at"] is None:
            cur = prices.get(r["symbol"], {}).get("metrics", {}).get("price", r["entry_price"])
            cost, value = r["shares"] * r["entry_price"] * k, r["shares"] * cur * k
            invested += cost
            market_value += value
            r.update(current_price=cur, pnl_krw=round(value - cost),
                     pnl_pct=round((cur / r["entry_price"] - 1) * 100, 2),
                     stop_hit=bool(r["stop_price"] and cur <= r["stop_price"]))
            open_rows.append(r)
        else:
            pnl = (r["exit_price"] - r["entry_price"]) * r["shares"] * k
            realized += pnl
            r.update(pnl_krw=round(pnl), pnl_pct=round((r["exit_price"] / r["entry_price"] - 1) * 100, 2))
            closed_rows.append(r)
    capital = float(user["capital_krw"])
    cash = capital - invested + realized
    return {
        "capital_krw": capital, "cash_krw": round(cash), "invested_krw": round(invested),
        "market_value_krw": round(market_value), "unrealized_krw": round(market_value - invested),
        "realized_krw": round(realized), "equity_krw": round(cash + market_value),
        "return_pct": round(((cash + market_value) / capital - 1) * 100, 2) if capital else 0,
        "fx_usdkrw": fx, "open": open_rows, "closed": closed_rows,
    }


def track_record() -> dict:
    """과거 추천이 이후 얼마나 움직였는지(현재가 기준)."""
    prices = _price_map()
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM recommendations ORDER BY created_at DESC LIMIT 200")]
    items = []
    for r in rows:
        cur = prices.get(r["symbol"], {}).get("metrics", {}).get("price")
        if cur is None:
            continue
        r["current_price"] = cur
        r["return_pct"] = round((cur / r["price"] - 1) * 100, 2)
        r["name"] = prices[r["symbol"]]["name"]
        items.append(r)
    n = len(items)
    return {
        "count": n,
        "avg_return_pct": round(sum(i["return_pct"] for i in items) / n, 2) if n else 0,
        "hit_rate_pct": round(sum(1 for i in items if i["return_pct"] > 0) / n * 100, 1) if n else 0,
        "items": items,
    }
