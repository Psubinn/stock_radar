"""시세 수집. live 모드는 yfinance(국내 .KS/.KQ, 미국 티커 공통), demo 모드는 합성 데이터.

주의: yfinance는 Yahoo Finance 비공식 라이브러리라 응답이 바뀌거나 막힐 수 있습니다.
안정성이 필요하면 국내는 한국투자증권 KIS Open API, 미국은 유료 데이터 API로 교체하세요.
fetch_history 함수의 반환 형식(OHLCV DataFrame)만 지키면 나머지 코드는 그대로 동작합니다.
"""
from __future__ import annotations

import hashlib
import logging

import numpy as np
import pandas as pd

from ..config import settings

log = logging.getLogger(__name__)

COLUMNS = ["Open", "High", "Low", "Close", "Volume"]


def _seed(symbol: str) -> int:
    return int(hashlib.md5(symbol.encode()).hexdigest()[:8], 16)


def _demo_history(symbol: str, days: int) -> pd.DataFrame:
    rng = np.random.default_rng(_seed(symbol))
    base = 50_000 if symbol.endswith((".KS", ".KQ")) else 150.0
    drift = rng.uniform(-0.002, 0.003)
    rets = rng.normal(drift, 0.018, days)
    close = base * np.exp(np.cumsum(rets))
    high = close * (1 + np.abs(rng.normal(0, 0.008, days)))
    low = close * (1 - np.abs(rng.normal(0, 0.008, days)))
    open_ = (high + low) / 2
    vol = rng.lognormal(13, 0.35, days)
    vol[-5:] *= rng.uniform(0.7, 2.2)  # 최근 거래량 변화
    idx = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=days)
    return pd.DataFrame({"Open": open_, "High": high, "Low": low, "Close": close, "Volume": vol}, index=idx)


def fetch_history(symbol: str, days: int = 180) -> pd.DataFrame:
    """일봉 OHLCV. 실패하면 빈 DataFrame."""
    if settings.mode == "demo":
        return _demo_history(symbol, days)
    try:
        import yfinance as yf

        period = "1y" if days > 180 else "6mo"
        df = yf.Ticker(symbol).history(period=period, interval="1d", auto_adjust=True)
        if df.empty:
            log.warning("시세 없음: %s", symbol)
            return pd.DataFrame(columns=COLUMNS)
        return df[COLUMNS].dropna().tail(days)
    except Exception as e:  # 네트워크·파싱 오류
        log.warning("시세 수집 실패 %s: %s", symbol, e)
        return pd.DataFrame(columns=COLUMNS)


def fetch_usdkrw() -> float:
    """원/달러 환율. 실패 시 1,400 가정(확인 필요 값이므로 화면에 표시됨)."""
    if settings.mode == "demo":
        return 1400.0
    try:
        import yfinance as yf

        df = yf.Ticker("KRW=X").history(period="5d")
        if not df.empty:
            return float(df["Close"].iloc[-1])
    except Exception as e:
        log.warning("환율 수집 실패: %s", e)
    return 1400.0
