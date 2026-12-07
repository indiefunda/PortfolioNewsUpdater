"""Core TypedDict schemas and Literal types for PortfolioNewsUpdater."""

from typing import Any, Literal, TypedDict

Sentiment = Literal["bullish", "bearish", "neutral"]
Tier = Literal["company", "macro", "global_markets", "sector"]


class SourceStat(TypedDict, total=False):
    fetched: int
    failed: int
    raw: int
    dropped_stale: int
    dropped_old: int
    dropped_junk: int
    dropped_irrelevant: int
    dropped_dup: int


class CompanyMeta(TypedDict, total=False):
    name_en: str
    name_zh: str
    aliases: list[str]
    subsidiaries: list[str]
    websites: list[str]
    hk_code: str
    sector: str
    country: str
    updated: str
    retry_after: str
    discovered: str


class NewsItem(TypedDict, total=False):
    id: str
    ticker: str
    source: str
    title: str
    title_en: str
    summary: str
    url: str
    date: str
    published_at: str
    fetched_at: str
    lang: str
    category: str
    importance: int
    sentiment: str
    push: bool
    pushed: int
    ai_analyzed: int
    delivery_failed: int
    duplicate_of: Any
    known_event: bool
    event_key: str
    story_key: str
    hash: str
    tier: str
    reason: str
    push_reason: str
    snippet: str
    body: str
    text: str
    form: str
    also_covered_by: list[str]
    staging_id: int
    orphan_rescues: int
    relevant: bool
    force_push: bool
    macro_tag: str


class Config(TypedDict, total=False):
    tickers: list[str]
    ticker_meta: dict[str, CompanyMeta]
    portfolio_note: str
    push_min_importance: int
    push_max_per_ticker: int
    max_digest_items: int
    push_max_age_hours: int
    max_news_age_hours: int
    news_retention_days: int
    seen_retention_days: int
    event_repeat_window_days: int
    macro_min_importance: int
    macro_max_items: int
    sector_watch: bool
    global_markets: bool
    exa_per_ticker: bool
    ai_base_url: str
    ai_model: str
    tavily_max_daily_searches: int
    tavily_max_monthly_searches: int
    exa_max_daily_searches: int
    exa_max_monthly_searches: int
    deepseek_max_daily_searches: int
    deepseek_max_monthly_searches: int
    heartbeat_after_quiet_runs: int
    heartbeat_reminder_every: int
    sources: dict[str, bool]
    macro_extra_keywords: list[str]
    custom_feeds: list[Any]
    web_url: str


class Secrets(TypedDict, total=False):
    telegram_bot_token: str
    telegram_chat_id: str
    ai_api_key: str
    deepseek_api_key: str
    tavily_api_key: str
    exa_api_key: str
    firebase_service_account: str


class RunRecord(TypedDict, total=False):
    timestamp: str
    status: str
    label: str
    duration_sec: float
    tickers_checked: int
    new_items: int
    analyzed_items: int
    sent_items: int
    macro_items: int
    heartbeat_sent: bool
    source_stats: dict[str, SourceStat]
    error: str
    warnings: list[str]
    push_decisions: dict[str, int]
