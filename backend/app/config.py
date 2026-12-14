"""환경 설정. backend/.env 파일 또는 환경변수로 덮어쓸 수 있습니다."""
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", env_file_encoding="utf-8", extra="ignore")

    # 실행 모드: demo = 인터넷·LLM 없이 합성 데이터로 동작 / live = 실제 수집
    mode: str = "demo"

    db_path: Path = BASE_DIR / "radar.db"
    watchlist_path: Path = BASE_DIR / "watchlist.json"

    # 앱 ↔ 서버 접근 토큰. 비우면 인증 없이 동작(같은 Wi-Fi 안에서만 쓰세요)
    api_token: str = ""

    # 주기 실행 간격(분)
    refresh_minutes: int = 30

    # 뉴스 분류용 LLM: OpenAI 호환 API (Kiro Gateway)
    llm_enabled: bool = True
    llm_timeout_sec: float = 30.0

    # OpenAI 호환 API (Kiro Gateway 기본 주소: http://localhost:8000)
    llm_base_url: str = "http://localhost:8000"
    llm_api_key: str = ""          # Kiro Gateway의 PROXY_API_KEY
    llm_model: str = "gpt-6.2-astra"

    # 네이버 뉴스 검색 API (선택). 비우면 Google News RSS만 사용
    naver_client_id: str = ""
    naver_client_secret: str = ""

    # 디스코드 알림 (채널 설정 → 연동 → 웹후크 → 웹후크 URL 복사)
    discord_webhook_url: str = ""
    discord_enabled: bool = True
    notify_exit: bool = True                 # 추천 해제 알림
    notify_news_min_impact: int = 3          # 중요 뉴스 기준: 영향도
    notify_news_min_sentiment: float = 0.5   # 중요 뉴스 기준: 호재/악재 강도(절댓값)
    daily_summary_time: str = "08:30"        # 일일 요약 시각 (HH:MM, 빈 값이면 끔)
    timezone: str = "Asia/Seoul"

    # 자동 모의투자 (시스템 판단대로 가상 계좌 운용)
    auto_enabled: bool = True
    auto_capital_krw: float = 5_000_000      # 시작 원금
    auto_exit_score: float = 50.0            # 보유 종목 점수가 이 아래로 떨어지면 매도
    auto_rebuy_cooldown_hours: int = 24      # 매도한 종목은 이 시간 동안 재매수 안 함
    auto_kr_fee_rate: float = 0.00015        # 국내 매매 수수료 (편도, 증권사마다 다름: 확인 필요)
    auto_kr_sell_tax: float = 0.0020         # 국내 매도 시 증권거래세 (연도·시장별로 다름: 확인 필요)
    auto_us_fee_rate: float = 0.0025         # 미국 매매 수수료 (편도, 증권사마다 다름: 확인 필요)
    auto_ignore_market_hours: bool = False   # True면 장 시간과 관계없이 매매(테스트용)

    # 뉴스 수집 범위
    news_lookback_days: int = 7
    news_per_ticker: int = 15

    # 점수 가중치 (합이 1일 필요는 없음)
    w_news: float = 0.45
    w_momentum: float = 0.30
    w_volume: float = 0.15
    w_trend: float = 0.10

    # 추천 기준 점수 (0~100)
    recommend_threshold: float = 60.0


settings = Settings()
