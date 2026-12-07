"""Core TypedDict schemas and Literal types aligned with runtime dictionaries."""

from typing import Any, Literal, TypedDict

Sentiment = Literal["positive", "negative", "neutral"]
Tier = Literal["macro", "global", "ticker"]


class SourceStat(TypedDict, total=False):
    fetched: int
    kept: int
    failed: int


class CompanyMeta(TypedDict, total=False):
    name_en: str
    name_zh: str
    aliases_zh: list[str]
    aliases_en: list[str]
    subsidiaries_zh: list[str]
    subsidiaries_other: list[str]
    keywords: list[str]
    website: str
    news_url: str
    subsidiary_websites: dict[str, str]
    hk_code: str
    last_updated: str
    lookup_attempted: bool
    authoritative: bool


class NewsItem(TypedDict, total=False):
    id: str
    ticker: str
    source: str
    title: str
    title_raw: str
    title_en: str
    summary: str
    impact: str
    url: str
    origin: str
    date: str
    published_at: str
    first_seen: str
    lang: str
    category: str
    importance: int | None
    sentiment: str
    push: bool
    pushed: int
    delivery_failed: int
    duplicate_of: Any
    known_event: bool
    is_dup: bool
    is_known: bool
    relevant: bool
    snippet: str
    also_covered_by: list[str]
    _hash: str
    _run_id: str
    _staging_id: int
    _tier: str


class Config(TypedDict, total=False):
    web_url: str
    enabled: bool
    tickers: list[str]
    ticker_meta: dict[str, CompanyMeta]
    portfolio_note: str
    ai_base_url: str
    ai_model: str
    push_mode: str
    push_min_importance: int
    push_min_score: int
    push_max_per_ticker: int
    max_digest_items: int
    max_items_per_run: int
    push_max_age_hours: int
    max_news_age_hours: int
    news_retention_days: int
    seen_retention_days: int
    event_repeat_window_days: int
    macro_enabled: bool
    macro_translate: bool
    macro_min_importance: int
    macro_max_per_run: int
    macro_triage_pool_max: int
    macro_keywords: list[str]
    sector_watch: bool
    sector_watch_max_per_run: int
    global_markets: bool
    global_markets_max_per_run: int
    exa_per_ticker: bool
    tavily_max_daily_searches: int
    tavily_max_monthly_searches: int
    exa_max_daily_searches: int
    exa_max_monthly_searches: int
    deepseek_max_daily_searches: int
    deepseek_max_monthly_searches: int
    heartbeat_after_quiet_runs: int
    heartbeat_reminder_every: int
    sources: dict[str, bool]
    rss_feeds: dict[str, list[str]]
    substack_feeds: list[str]
    web_allowed_emails: list[str]


class Secrets(TypedDict, total=False):
    telegram_bot_token: str
    telegram_chat_id: str
    ai_api_key: str
    deepseek_api_key: str
    tavily_api_key: str
    exa_api_key: str


class RunRecord(TypedDict, total=False):
    timestamp: str
    status: str
    tickers_checked: int
    new_items: int
    rescued_items: int
    sent_items: int
    duration_sec: float | None
    error: str | None
    heartbeat_sent: bool
    alerts_failed: list[str]
    source_stats: dict[str, SourceStat]
    source_warnings: list[str]
