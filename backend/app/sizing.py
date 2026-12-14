"""리스크 기반 투자 비중 계산.

원칙: "얼마나 벌 수 있나"가 아니라 "틀렸을 때 얼마나 잃나"로 수량을 정합니다.
  1) 손절가 = 현재가 - ATR × 배수
  2) 1회 허용 손실 = 원금 × risk_per_trade_pct
  3) 수량 = 허용 손실 / 주당 손실폭   (단, 한 종목 최대 비중으로 상한)
  4) 점수가 기준선에 가까우면 절반, 100에 가까우면 전량 (확신도 조정)
  5) 전체 추천 합계가 max_total_exposure_pct를 넘으면 비례 축소 (apply_exposure_cap)

이 결과는 학습·참고용 계산값이며 투자 권유가 아닙니다.
"""
from __future__ import annotations

import math


def suggest_position(*, price: float, atr_value: float, currency: str, fx_usdkrw: float,
                     score: float, threshold: float, user: dict) -> dict:
    capital = float(user["capital_krw"])
    fx = fx_usdkrw if currency == "USD" else 1.0
    price_krw = price * fx

    stop_distance = atr_value * float(user["atr_stop_multiple"])
    stop_price = max(price - stop_distance, 0.0)
    risk_budget_krw = capital * float(user["risk_per_trade_pct"]) / 100
    per_share_risk_krw = stop_distance * fx

    base = {
        "shares": 0, "amount_krw": 0, "weight_pct": 0.0,
        "stop_price": round(stop_price, 2), "stop_pct": round(-stop_distance / price * 100, 1) if price else 0,
        "max_loss_krw": 0, "conviction": 0.0, "currency": currency, "fx_usdkrw": fx_usdkrw,
    }
    if score < threshold or price <= 0 or per_share_risk_krw <= 0:
        base["note"] = "기준 점수 미달" if score < threshold else "데이터 부족"
        return base

    shares_by_risk = risk_budget_krw / per_share_risk_krw
    shares_by_cap = capital * float(user["max_position_pct"]) / 100 / price_krw
    conviction = 0.5 + 0.5 * min(1.0, max(0.0, (score - threshold) / max(100 - threshold, 1e-9)))
    shares = math.floor(min(shares_by_risk, shares_by_cap) * conviction)

    if shares <= 0:
        base["note"] = "원금 대비 1주 가격이 너무 큼"
        base["conviction"] = round(conviction, 2)
        return base

    amount = shares * price_krw
    return {
        **base,
        "shares": shares,
        "amount_krw": round(amount),
        "weight_pct": round(amount / capital * 100, 1),
        "max_loss_krw": round(shares * per_share_risk_krw),
        "conviction": round(conviction, 2),
        "limited_by": "risk" if shares_by_risk <= shares_by_cap else "max_position",
    }


def apply_exposure_cap(positions: list[dict], user: dict) -> list[dict]:
    """추천 종목 합계 비중이 상한을 넘으면 각 종목 수량을 같은 비율로 줄입니다."""
    capital = float(user["capital_krw"])
    cap = capital * float(user["max_total_exposure_pct"]) / 100
    total = sum(p["amount_krw"] for p in positions)
    if total <= cap or total == 0:
        return positions
    ratio = cap / total
    for p in positions:
        if p["shares"] <= 0:
            continue
        unit = p["amount_krw"] / p["shares"]
        risk_unit = p["max_loss_krw"] / p["shares"]
        p["shares"] = math.floor(p["shares"] * ratio)
        p["amount_krw"] = round(p["shares"] * unit)
        p["max_loss_krw"] = round(p["shares"] * risk_unit)
        p["weight_pct"] = round(p["amount_krw"] / capital * 100, 1)
        p["note"] = f"전체 비중 상한({user['max_total_exposure_pct']}%)으로 축소"
    return positions
