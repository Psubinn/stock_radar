"""뉴스 수집.

- Google News RSS: 키 없이 국내(ko)·미국(en) 모두 검색 가능
- 네이버 뉴스 검색 API: .env에 NAVER_CLIENT_ID/SECRET을 넣으면 국내 종목에 추가 사용
- demo 모드: 합성 헤드라인

수집하는 것은 제목·링크·출처·시각뿐입니다. 기사 본문은 저장하지 않습니다(저작권·약관 고려).
"""
from __future__ import annotations

import hashlib
import html
import logging
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import httpx

from ..config import settings

log = logging.getLogger(__name__)

TAG_RE = re.compile(r"<[^>]+>")


def news_id(url: str, title: str) -> str:
    return hashlib.sha1((url or title).encode()).hexdigest()


def _clean(text: str) -> str:
    return html.unescape(TAG_RE.sub("", text or "")).strip()


def _to_iso(dt: datetime | None) -> str:
    if dt is None:
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _google_news(query: str, market: str, limit: int) -> list[dict]:
    import feedparser

    if market == "KR":
        params = "hl=ko&gl=KR&ceid=KR:ko"
    else:
        params = "hl=en-US&gl=US&ceid=US:en"
    q = quote(f"{query} when:{settings.news_lookback_days}d")
    url = f"https://news.google.com/rss/search?q={q}&{params}"
    try:
        resp = httpx.get(url, timeout=15, follow_redirects=True)
        resp.raise_for_status()
    except Exception as e:
        log.warning("Google News 실패 %s: %s", query, e)
        return []
    feed = feedparser.parse(resp.content)
    out = []
    for entry in feed.entries[:limit]:
        published = None
        if getattr(entry, "published", None):
            try:
                published = parsedate_to_datetime(entry.published)
            except Exception:
                published = None
        source = getattr(getattr(entry, "source", None), "title", None) or "Google News"
        out.append({
            "title": _clean(entry.title),
            "url": entry.link,
            "source": source,
            "published_at": _to_iso(published),
        })
    return out


def _naver_news(query: str, limit: int) -> list[dict]:
    if not (settings.naver_client_id and settings.naver_client_secret):
        return []
    try:
        resp = httpx.get(
            "https://openapi.naver.com/v1/search/news.json",
            params={"query": query, "display": min(limit, 100), "sort": "date"},
            headers={
                "X-Naver-Client-Id": settings.naver_client_id,
                "X-Naver-Client-Secret": settings.naver_client_secret,
            },
            timeout=15,
        )
        resp.raise_for_status()
    except Exception as e:
        log.warning("네이버 뉴스 실패 %s: %s", query, e)
        return []
    out = []
    for item in resp.json().get("items", []):
        try:
            published = parsedate_to_datetime(item.get("pubDate"))
        except Exception:
            published = None
        out.append({
            "title": _clean(item.get("title")),
            "url": item.get("originallink") or item.get("link"),
            "source": "네이버 뉴스",
            "published_at": _to_iso(published),
        })
    return out


# ---------- demo ----------
_DEMO_KR = [
    ("{name}, 분기 실적 시장 예상치 상회", 1),
    ("{name}, 대규모 해외 수주 계약 체결", 1),
    ("{name} 목표주가 상향…증권가 '저평가'", 1),
    ("{name}, 신제품 출시 지연 우려", -1),
    ("{name} 관련 규제 강화 가능성 제기", -1),
    ("{name}, 자사주 매입 결정", 1),
    ("{name} 주가 보합…거래량 평이", 0),
]
_DEMO_US = [
    ("{name} beats quarterly earnings estimates", 1),
    ("{name} announces major partnership deal", 1),
    ("Analysts raise price target on {name}", 1),
    ("{name} faces regulatory probe", -1),
    ("{name} warns of weaker guidance", -1),
    ("{name} unveils share buyback program", 1),
    ("{name} shares trade flat in quiet session", 0),
]


def _demo_news(ticker: dict, limit: int) -> list[dict]:
    seed = int(hashlib.md5(ticker["symbol"].encode()).hexdigest()[:8], 16)
    pool = _DEMO_KR if ticker["market"] == "KR" else _DEMO_US
    now = datetime.now(timezone.utc)
    out = []
    n = 3 + seed % 4
    for i in range(min(n, limit)):
        tmpl, _ = pool[(seed + i * 3) % len(pool)]
        out.append({
            "title": tmpl.format(name=ticker["name"]),
            "url": f"https://example.com/demo/{ticker['symbol']}/{i}",
            "source": "DEMO",
            "published_at": _to_iso(now - timedelta(hours=6 * i + seed % 5)),
        })
    return out


def fetch_news(ticker: dict) -> list[dict]:
    """종목별 최근 뉴스(중복 제거, 최신순)."""
    limit = settings.news_per_ticker
    if settings.mode == "demo":
        items = _demo_news(ticker, limit)
    else:
        query = ticker.get("query") or ticker["name"]
        items = _google_news(query, ticker["market"], limit)
        if ticker["market"] == "KR":
            items += _naver_news(query, limit)

    cutoff = datetime.now(timezone.utc) - timedelta(days=settings.news_lookback_days)
    seen, out = set(), []
    for it in items:
        key = it["title"][:60]
        if key in seen or not it["title"]:
            continue
        if datetime.fromisoformat(it["published_at"]) < cutoff:
            continue
        seen.add(key)
        it["id"] = news_id(it["url"], it["title"])
        out.append(it)
    out.sort(key=lambda x: x["published_at"], reverse=True)
    return out[:limit]
