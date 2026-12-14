"""종목 점수 계산 (0~100). 모든 하위 신호는 -1 ~ +1로 정규화한 뒤 가중 평균합니다.

- news     : 최근 뉴스 호재/악재 × 영향도 × 시간 감쇠(반감기 48시간)
- momentum : 20일·60일 수익률
- volume   : 최근 5일 거래량 / 20일 평균 (가격 방향과 같은 부호)
- trend    : 종가와 20·60일 이동평균의 배열
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

import pandas as pd

from .config import settings

NEWS_HALF_LIFE_H = 48.0


def _tanh(x: float) -> float:
    return math.tanh(x)


def news_signal(analyses: list[dict], now: datetime | None = None) -> tuple[float, list[dict]]:
    """analyses: [{title, published_at, analysis:{...}}] → (신호, 기여도 큰 순 기사 목록)."""
    now = now or datetime.now(timezone.utc)
    total = 0.0
    contribs = []
    for n in analyses:
        a = n.get("analysis") or {}
        if not a.get("relevant", True):
            continue
        age_h = max(0.0, (now - datetime.fromisoformat(n["published_at"])).total_seconds() / 3600)
        decay = 0.5 ** (age_h / NEWS_HALF_LIFE_H)
        c = a.get("sentiment", 0.0) * a.get("impact", 1) * decay
        total += c
        if c != 0:
            contribs.append({"title": n["title"], "url": n.get("url"), "contribution": round(c, 3),
                             "event_type": a.get("event_type"), "reason": a.get("reason")})
    contribs.sort(key=lambda x: abs(x["contribution"]), reverse=True)
    return _tanh(total / 3.0), contribs


def atr(df: pd.DataFrame, n: int = 14) -> float:
    high, low, close = df["High"], df["Low"], df["Close"]
    prev = close.shift(1)
    tr = pd.concat([high - low, (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)
    return float(tr.rolling(n).mean().iloc[-1])


def price_signals(df: pd.DataFrame) -> dict | None:
    if df is None or len(df) < 61:
        return None
    close, vol = df["Close"], df["Volume"]
    last = float(close.iloc[-1])
    r5 = last / float(close.iloc[-6]) - 1
    r20 = last / float(close.iloc[-21]) - 1
    r60 = last / float(close.iloc[-61]) - 1
    ma20 = float(close.rolling(20).mean().iloc[-1])
    ma60 = float(close.rolling(60).mean().iloc[-1])
    vol_ratio = float(vol.tail(5).mean() / max(vol.tail(20).mean(), 1e-9))

    momentum = _tanh((0.6 * r20 + 0.4 * r60) / 0.15)
    direction = 1 if r5 >= 0 else -1
    volume = direction * _tanh(max(0.0, vol_ratio - 1) / 0.5)
    if last > ma20 > ma60:
        trend = 1.0
    elif last < ma20 < ma60:
        trend = -1.0
    else:
        trend = 0.3 if last > ma60 else -0.3

    return {
        "price": last, "r5": r5, "r20": r20, "r60": r60, "ma20": ma20, "ma60": ma60,
        "vol_ratio": vol_ratio, "atr": atr(df),
        "momentum": momentum, "volume": volume, "trend": trend,
    }


def composite(news: float, ps: dict) -> float:
    w = {"news": settings.w_news, "momentum": settings.w_momentum,
         "volume": settings.w_volume, "trend": settings.w_trend}
    s = (w["news"] * news + w["momentum"] * ps["momentum"] + w["volume"] * ps["volume"]
         + w["trend"] * ps["trend"]) / sum(w.values())
    return round(50 + 50 * s, 1)


def explain(news: float, ps: dict, contribs: list[dict]) -> list[str]:
    """화면에 보여줄 근거 문장."""
    out = []
    if contribs:
        pos = sum(1 for c in contribs if c["contribution"] > 0)
        neg = sum(1 for c in contribs if c["contribution"] < 0)
        out.append(f"최근 뉴스 호재 {pos}건 / 악재 {neg}건 (뉴스 신호 {news:+.2f})")
        top = contribs[0]
        title = top["title"] if len(top["title"]) <= 50 else top["title"][:50] + "…"
        out.append(f"가장 영향 큰 뉴스: {title}")
    else:
        out.append("최근 의미 있는 뉴스 없음")
    out.append(f"20일 수익률 {ps['r20'] * 100:+.1f}%, 60일 {ps['r60'] * 100:+.1f}%")
    out.append(f"최근 5일 거래량이 20일 평균의 {ps['vol_ratio']:.1f}배")
    if ps["trend"] == 1.0:
        out.append("정배열 (종가 > 20일선 > 60일선)")
    elif ps["trend"] == -1.0:
        out.append("역배열 (종가 < 20일선 < 60일선)")
    return out
