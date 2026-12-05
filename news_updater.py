#!/usr/bin/env python3
"""
PortfolioNewsUpdater - free stock news monitor (v2 - Chinese-first).

Runs on a Google Cloud "Always Free" e2-micro VM. Twice a day, Monday to
Friday (00:00 and 09:15 ET - the cron entries carry day-of-week 1-5) it
checks the configured tickers for NEW information since the last run - and for
Chinese companies it searches CHINESE news sources using the company's Chinese
name and its subsidiaries (e.g. LX -> 乐信, 分期乐, 桔子理财), plus official
HKEX filings for dual-listed ADRs/HK stocks, because that is where the real
edge is for US-listed Chinese companies. Everything found is stored in a SQLite
news database, translated to English, entity-verified and scored by AI, and
only the most important items are pushed to Telegram.

Pipeline (v2):
  TICKERS (+ Chinese names/aliases/subsidiaries + websites + HK codes)
    -> [SEC EDGAR official JSON (exact acceptanceDateTime + 6-K/8-K exhibit
       text), HKEX official filings (prefix.do -> stockId -> titleSearchServlet),
       Yahoo Finance & Seeking Alpha ticker RSS, Substack search & feeds,
       Eastmoney 股吧 (Guba), Google News EN/ZH, Google News site: (official
       websites), Eastmoney, Eastmoney/Sina 7x24 wires, Tavily, DeepSeek Search
       (Chinese index), RSS]
    -> NORMALIZE -> RELEVANCE + JUNK GATES -> DEDUPLICATE (SQLite exact hash)
    -> stage every new item; AI ANALYSIS (one batched call per ticker):
       entity relevance check, translate to English, summarize, categorize,
       importance 1-10, sentiment, push/store, AND folded dedup (same-batch
       duplicate_of + known_event vs pushed_stories ledger)
    -> promote ONE canonical row per event into `news`
    -> PUSH selection: fail-closed AI check + primary-event protection +
       age/repeat gates + regulatory force-push, ranked by importance (Chinese
       sources weigh higher), per-ticker cap, max_digest_items -> TELEGRAM
    -> ROLLING CLEANUP: news kept 21 days, dedup hashes 21 days (configurable)

New CLI modes:
  --force          bypass the schedule guard (panel "Run now" uses this)
  --dry-run        do everything except sending Telegram (prints the digest)
  --no-write       do everything except touching ANY state (in-memory DB, no
                   writes, no alerts, no Tavily credit usage) - safe testing
  --dump-news[=TICKER]   print the stored news as JSON and exit
                         (used by the panel's "stored news" browse view)
  --dump-lookup    print the company lookup (names/subsidiaries/websites)
  --dump-usage     print the Tavily / EXA / DeepSeek usage counters (panel meter)
  --rediscover[=TICKER]  force a re-discovery of the company lookup now
  --purge-junk-domains   delete stored rows sitting on content-farm/spam
                   domains (the junk-domain gate only stops NEW ones);
                   combine with --dry-run to list them without deleting
  --purge-duplicates[=TICKER]  delete same-story duplicates from the stored
                   news, keeping the best copy of each (never deletes a row
                   that was pushed); --dry-run lists them instead

Reads config_local.json and secrets_local.json (both git-ignored), plus the
auto-grown company_lookup.json and tavily_usage.json (also git-ignored).
"""

import base64
import errno
import hashlib
import html
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import urllib.parse
from datetime import datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

import feedparser
import requests

# Never crash printing Chinese titles on a non-UTF-8 console (e.g. Windows
# cp1252) - re-encode instead of raising.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# edgartools - SEC EDGAR access. If it's missing, RSS + AI still work.
try:
    from edgar import Company, set_identity
    SEC_AVAILABLE = True
except Exception:
    SEC_AVAILABLE = False

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "config_local.json")
SECRETS_FILE = os.path.join(BASE_DIR, "secrets_local.json")
DB_FILE = os.path.join(BASE_DIR, "news.db")
# --db=PATH: run against a different database file. Combined with
# --lookback-hours this simulates a window ("what would the reader have been
# sent over the last N hours") on a COPY, so the live database, its `seen`
# ledger and its repeat state are never disturbed.
for _dbarg in sys.argv:
    if _dbarg.startswith("--db="):
        DB_FILE = os.path.abspath(_dbarg.split("=", 1)[1].strip())
        break
RUN_HISTORY_FILE = os.path.join(BASE_DIR, "news_run_history.json")
TAVILY_USAGE_FILE = os.path.join(BASE_DIR, "tavily_usage.json")
# Exclusive-run marker (flock); see acquire_run_lock().
RUN_LOCK_FILE = "news_updater.lock"

EASTERN = ZoneInfo("America/New_York")
# Wall-clock zone for the Chinese sources (Eastmoney search / 7x24 wire, Sina
# 7x24): their naive date strings are BEIJING time, not Eastern. Parsing them
# as Eastern made items look ~12h older than they are, so the delta filter
# (pub_dt < since_dt) could drop brand-new wire items inside the lookback
# window. Chinese fetchers normalize their dates via _zh_date_to_et().
BEIJING = ZoneInfo("Asia/Shanghai")

HEADERS = {
    "User-Agent": "PortfolioNewsUpdater/2.0 (personal stock news monitor)",
    "Accept-Encoding": "gzip, deflate",
}

TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"

# AI provider default (DeepSeek is OpenAI-compatible).
DEFAULT_AI_BASE = "https://api.deepseek.com"
DEFAULT_AI_MODEL = "deepseek-v4-flash"

RUN_HISTORY_LIMIT = 200

# Rolling retention ("always ~3 weeks of news"):
#   - `news` rows (the browseable/translated database) are kept NEWS_RETENTION_DAYS.
#   - `seen` hashes are kept the SAME length: once a story leaves the window,
#     a recycled re-publication is treated as fresh again (the user WANTS
#     recycled news to reach them). Re-push of the same story INSIDE the
#     window is still prevented by semantic dedup (history = the seen ledger).
# Both configurable in config_local.json.
NEWS_RETENTION_DAYS = 21
SEEN_RETENTION_DAYS = 21
DB_SIZE_LIMIT_BYTES = 50 * 1024 * 1024  # 50 MB
# Content-aware junk purge, applied by prune_db on every run: a stored row that
# was never pushed and scored at or below this bar is deleted once it is older
# than the grace window (so the panel keeps showing what just arrived). 0 turns
# it off. The manual --purge-junk command remains for a one-off cleanup.
JUNK_IMPORTANCE_MAX = 2
JUNK_GRACE_HOURS = 36

# The company knowledge base: per-ticker Chinese/local names, aliases and
# subsidiaries (e.g. LX -> 乐信 + 分期乐 + Fenqile + Indonesia companies).
# Auto-grown: a ticker not present (or stale/sparse) is looked up online and
# the profile is written back here. Git-ignored runtime data (like news.db).
COMPANY_LOOKUP_FILE = os.path.join(BASE_DIR, "company_lookup.json")
# How often each ticker's company profile is re-searched for NEW subsidiaries
# (default 30 days = monthly). Each re-discovery costs ~1-2 Tavily searches +
# 1 AI call per ticker, and fires a Telegram alert when new names are found.
# New tickers are discovered on their first run; failed lookups retry weekly.
LOOKUP_REFRESH_DAYS = 30

# SEC identity (required by edgartools / SEC fair-access policy). NOTE: the
# email part is REQUIRED by edgartools for filing-level requests (f.obj(),
# f.text()); without it, enrichment silently fails. Replace with your own
# contact email if you prefer.
SEC_IDENTITY = "PortfolioNewsUpdater personal-use news monitor news@example.com"
# SEC requests made with plain `requests` (the exhibit fetch) need the same
# descriptive User-Agent the fair-access policy asks for.
SEC_USER_AGENT = SEC_IDENTITY

# Eastmoney (东方财富) search API - public JSONP endpoint used to search
# Chinese financial news by company name (works for US-listed Chinese
# companies, e.g. code=LX pages). No key required.
EASTMONEY_SEARCH_API = "https://search-api-web.eastmoney.com/search/jsonp"

# Baidu news search page (best-effort source; degrades gracefully).
BAIDU_NEWS_URL = "https://www.baidu.com/s"

# Tavily - agent-grade news search (free plan: 1,000 credits/month).
# topic=news + days= recency filter finds fresh Chinese coverage.
TAVILY_API = "https://api.tavily.com/search"

# EXA - neural/semantic search (free plan ~1,000 credits/month). Finds pages
# ABOUT a concept, not just containing keywords - catches differently-worded
# big news the regex never sees, and related entities during discovery.
# Hard-budgeted (daily + monthly, tracked in exa_usage.json).
EXA_API = "https://api.exa.ai/search"
EXA_MAX_DAILY_SEARCHES = 32
EXA_MAX_MONTHLY_SEARCHES = 980
# Per-ticker EXA is skipped when the free sources already found at least this
# many NEW items for the ticker that run (EXA fills the gaps the free sources
# leave - busy days cost nothing, quiet days find the conceptually-relevant
# big news).
EXA_MIN_FREE_ITEMS = 6
EXA_USAGE_FILE = os.path.join(BASE_DIR, "exa_usage.json")

# DeepSeek Search / Fetch API (launched 2026-10-16). An in-house search engine
# with the SAME bearer key as the DeepSeek model API:
#   POST https://api.deepseek.com/v1/tools/search   {query, count, need_content}
#   POST https://api.deepseek.com/v1/tools/fetch    {url}
# Billing is per SUCCESSFUL request ($0.75 / 1,000) - a search that returns an
# empty results array is free - so the budget counts only billable calls. It is
# the cheapest of the three paid sources by two orders of magnitude, and its
# Chinese coverage is the reason it is here: it is the only paid source that
# indexes Chinese outlets on its own.
DEEPSEEK_SEARCH_API = "https://api.deepseek.com/v1/tools/search"
DEEPSEEK_FETCH_API = "https://api.deepseek.com/v1/tools/fetch"
DEEPSEEK_USAGE_FILE = os.path.join(BASE_DIR, "deepseek_usage.json")
# 100 billable searches/day and 2,000/month is ~$1.50/month at worst, and in
# practice far less: one query per ticker per run plus macro is ~14/day for the
# six-stock portfolio. Raise it in the panel if you hold more names.
DEEPSEEK_MAX_DAILY_SEARCHES = 100
DEEPSEEK_MAX_MONTHLY_SEARCHES = 2000
# Corporate actions and HK filings are ANNOUNCED ONCE and then only covered for
# a day or two. A 24h delta misses them (the LU 1-for-10 reverse split was
# announced on 30 Sep and was still invisible on 18 Oct). These sources
# therefore always look back three weeks; the seen/story ledger stops repeats.
DEEPSEEK_CORP_DAYS = 21
# Press follow-ups arrive a day or two after the event, so the rotating site
# query looks back a week rather than at the last-fetch delta.
DEEPSEEK_PRESS_DAYS = 7
# One press outlet per run, rotating daily. A multi-site OR query returned
# almost nothing when combined with before:/lang:, while a single site with
# after: returns the paper's own articles (measured on 证券时报).
DEEPSEEK_PRESS_SITES = ("stcn.com", "cls.cn", "yicai.com", "21jingji.com",
                        "cnstock.com")
# The corporate/HK queries return a lot of profile and quote pages for a quiet
# name (measured: "奇富科技 (QFIN) 公司做什麼", "03660.HK奇富科技-S", HKEX PDF
# covers). A result must carry an EVENT word to be worth ingesting; otherwise
# it is a fact sheet, not news.
DEEPSEEK_CORP_TERMS = (
    "合股", "并股", "拆股", "ads", "退市", "私有化", "回购", "分红", "派息",
    "供股", "盈利预警", "盈警", "业绩预告", "业绩快报", "亏损", "财报",
    "公告", "委任", "辞任", "董事", "股东", "减持", "增持", "诉讼", "罚",
    "监管", "停牌", "复牌", "要约", "收购", "出售",
    # English titles from HKEX summaries and English wires.
    "appointment", "cfo", "resign", "dividend", "buyback", "reverse split",
    "delisting", "profit warning", "earnings", "annual general meeting",
)
DEEPSEEK_PRESS_TERMS = DEEPSEEK_CORP_TERMS + (
    "业绩", "营收", "净利", "目标价", "评级", "分析师", "股价", "下跌",
    "上涨", "传闻", "回应", "合作", "发布", "推出",
)
# Account-level QPS is 5 (shared by Search and Fetch), and our calls are
# sequential, so no throttling is needed. A 402 means the balance is empty:
# stop calling for the rest of the run instead of retrying every ticker.
_DEEPSEEK_EXHAUSTED = False
# Per-ticker EXA neural search. OFF by default: measured over 616 stored Exa
# rows, 610 never mentioned the company (the neural query's sector tail returned
# the whole industry), and 5-8 of every 8 results were discarded as undated, so a
# paid credit per ticker per run bought almost nothing. The EXA allowance is far
# better spent on the macro tier. Turn on with config "exa_per_ticker": true.
EXA_PER_TICKER_DEFAULT = False
# Semantic macro query - one EXA news search per run for BIG China news
# (monetary, fiscal, fintech regulation, market risk) without relying on the
# exact keywords.
MACRO_EXA_QUERY = ("中国 重大经济政策 金融监管 助贷 消费金融 互联网保险 十不得 "
                   "金融黑灰产 反催收 消费贷ABS 流动性 降息 降准 刺激 "
                   "对金融科技、互联网保险和消费信贷公司的影响")

# Matches CJK characters to tag items as Chinese-language.
CJK_RE = re.compile(r"[\u4e00-\u9fff]")

# --no-write mode: run the whole pipeline WITHOUT touching any state (no DB
# writes, no lookup writes, no run history, no Tavily credit usage). The DB
# is opened in-memory. Safe for repeated testing - combine with --dry-run.
NO_WRITE = False

# --lookback-hours=N: ignore each source's last-fetch delta and read the last N
# hours instead. The normal pipeline is purely incremental (it asks each source
# only for what appeared since the previous run), which is right for production
# but makes it impossible to answer "what would the reader have been sent over
# the last four days?". This mode answers exactly that. The repeat gates
# (pushed_stories / event keys) still apply, so nothing already delivered is
# sent twice.
BACKFILL_HOURS = 0.0

# How far back each run re-reads before the previous run's timestamp. It closes
# the indexing-lag gap: a source that takes minutes to index an article would
# otherwise lose, for ever, anything published just before a run.
DELTA_OVERLAP_HOURS = 12.0

# How many Chinese search terms we build per ticker (name + aliases +
# subsidiaries), capped so we stay polite to free APIs and keep Tavily
# credit usage low.
MAX_ZH_TERMS = 8
# Sub-queries per ticker per run for Eastmoney (1 per term).
EASTMONEY_MAX_QUERIES = 8
# Tavily free plan = 1,000 credits/month; 1 basic search = 1 credit.
# Defaults are conservative: a daily cap of 15 (~450/month worst case) plus a
# monthly hard cap of 850 as insurance, and an adaptive skip that avoids using
# Tavily for tickers the free sources already covered.
TAVILY_MAX_DAILY_SEARCHES = 30
TAVILY_MAX_MONTHLY_SEARCHES = 900
# If the free sources (GoogleNewsZH + Eastmoney + Baidu) already found at
# least this many NEW items for a ticker in the current run, skip Tavily for
# it (budget save - Tavily is the scarce resource).
TAVILY_MIN_FREE_ITEMS = 4

# Hard freshness backstop: any item whose PUBLISH time is older than this
# many hours is dropped at ingestion, regardless of what the source returned
# (search APIs - EXA neural search especially - sometimes ignore their own
# date filters and serve months-old articles as "brand-new"). 96h covers even
# a long weekend between runs; 0 disables. Configurable: max_news_age_hours.
MAX_NEWS_AGE_HOURS = 96

# ---------------------------------------------------------------------------
# News-quality gates (the "is this actually about MY company, and is it NEW?"
# layer). These exist because relevance and repetition - not the scoring -
# are what makes a digest feel like noise.
# ---------------------------------------------------------------------------
# Any item whose publish time is older than this is stored but NEVER pushed,
# no matter what the AI scored it. This is the code-level guard against
# recycled coverage of an event the user already has (e.g. earnings results
# re-reported days later by another outlet). Regulatory force-pushes are
# exempt (a penalty is news whenever it surfaces). Configurable:
# push_max_age_hours; 0 disables.
PUSH_MAX_AGE_HOURS = 72
# A stored item that has never been analysed (trimmed out of a busy run) is
# re-queued by rescue_orphans. Cap that recovery batch generously so the tail
# always drains instead of starving behind the newest items.
ORPHAN_RESCUE_LIMIT = 120
# Consecutive failures before a rescued orphan is left alone (never loops).
ORPHAN_MAX_RESCUES = 3
# Optional "sector watch" tier: semantically-relevant SECTOR news that does
# not mention the company itself (e.g. Chinese insurance-sector regulation for
# HUIZ/YB). Off by default - the user's complaint was exactly this class of
# item - but when enabled it is labelled and capped separately instead of
# being mixed into the per-ticker digest. Configurable: sector_watch.
SECTOR_WATCH_DEFAULT = False
SECTOR_WATCH_MAX_PER_RUN = 2
# Global-markets tier: genuinely systemic US/global items (Fed decisions, CPI,
# payrolls) that move Chinese ADRs. Kept SEPARATE from 📢 CHINA MACRO - which
# stays reserved for China policy - and capped hard. Off by default because a
# daily "Nasdaq Golden Dragon index closed down X%" is not actionable news.
# Configurable: global_markets.
GLOBAL_MARKETS_DEFAULT = False
GLOBAL_MARKETS_MAX_PER_RUN = 2
# How many macro/global candidates may be STORED per run. The wires produce
# dozens of macro-ish items per run but only the top few are ever pushed, so
# storing them all just filled the browsable DB with rows that never got an AI
# score (they showed as "—" in the panel). Everything not stored is simply not
# seen again, so the DB stays a record of notable macro news.
MACRO_STORE_MAX_PER_RUN = 12
# Which macro sources win the (bounded) storage slots when a run finds more than
# the cap allows. Lower wins. Industry regulation and regulator documents are the
# user's core alpha, so they are never crowded out by the wire tape.
MACRO_SOURCE_PRIORITY = {
    "Sector": 0,        # industry rules by theme (15 lenders audited, etc.)
    "Regulator": 1,     # NFRA/CSRC/PBoC penalty documents
    "ExaMacro": 2,      # semantic macro
    "GoogleNewsMacro": 2,
    "Eastmoney724": 3,  # the wire tape
    "Sina724": 3,
}
# Minimum AI score for an item to occupy a CHINA MACRO seat. The macro section
# is pushed in addition to the digest seats and was never floor-capped, so a
# routine item scored 4 used to take one of its three places. Configurable:
# macro_min_importance; 0 disables the floor.
MACRO_MIN_IMPORTANCE = 6
# How many candidates the AI gets to judge per run. The regex gate used to do
# this job with the result that the tape's junk (hydrogen-pilot notices, another
# country's RMB clearing bank, index recaps) was stored while the model never saw
# it: the wires were not even filtered by the gate. A wider pool plus the AI's
# relevance call replaces that judgement. ~60 items is roughly 3-4k tokens.
MACRO_TRIAGE_POOL_MAX = 60

# The relevance test handed to the model for the macro/global tiers. Written
# from the user's own junk reports, because "is this macro?" is not the question -
# "does this change anything for MY portfolio?" is.
#
# The holdings list is built from the CONFIG, not baked in. It used to name three
# tickers of one specific portfolio ("QFIN/奇富科技, LX/乐信, LU/陆金所 ... consumer-
# lending fintech"), which quietly mis-tested any other watchlist: add a US stock
# or a retailer and the model was still told to care about Chinese consumer
# lending. `portfolio_note` (config) lets the user describe the focus in their own
# words; without it the test still works from the ticker names alone.
RELEVANCE_TEST_HEADER = (
    "RELEVANCE TEST - you are filtering a financial newswire for ONE investor "
    "whose watchlist is: {holdings}. For each item decide relevant=true ONLY if it "
    "could change what that investor thinks about those holdings or their sector. "
    "Be STRICT: the wire prints thousands of items a day and a false positive is "
    "worse than a false negative.\n"
    "relevant=TRUE examples:\n"
    "  - policy or regulation that directly governs those companies' business, "
    "their market or their funding\n"
    "  - central-bank rate decisions and inflation/labour surprises that move "
    "rate expectations in the market where they are listed\n"
    "  - tariffs, sanctions, export controls, delisting or listing rules that "
    "affect them or their home market\n"
    "  - news about one of the holdings' own sector peers that changes the "
    "competitive picture\n"
    "relevant=FALSE examples (these are the ones to reject):\n"
    "  - ANY other country's purely domestic news: 'Sri Lanka RMB clearing bank "
    "opened in Colombo', India fuel taxes, KFC/Pepsi deals, Alcoa results\n"
    "  - geopolitics, military action, disasters, accidents, sport\n"
    "  - industrial/energy/technology policy with no link to these businesses "
    "('three ministries approve hydrogen pilots in five city clusters')\n"
    "  - an index recap that lists constituent moves ('Nasdaq Golden Dragon "
    "China Index falls 0.5%; X -7.5%, Y -4.3%')\n"
    "  - a single unrelated listed company's announcement (a placement approval, "
    "a director's share sale, someone else's penalty)\n"
    "  - a data point with no rate or demand implication for those businesses "
    "(a regional manufacturing index, money-market fund assets, foreign central "
    "banks' Treasury holdings)\n"
    "  - small talk from a central-bank official with no policy signal\n"
)


def portfolio_brief(config, limit=14):
    """
    One line naming the user's holdings, built from THEIR config.

    Used by the macro relevance test and the impact framing, so the model is
    always told about the actual watchlist instead of a hardcoded one.
    """
    tickers = [str(t).strip().upper() for t in (config.get("tickers") or [])
               if str(t).strip()]
    meta_all = config.get("ticker_meta") or {}
    parts = []
    for t in tickers[:limit]:
        meta = meta_all.get(t) or {}
        label = str(meta.get("name_zh") or meta.get("name_en") or "").strip()
        parts.append(f"{t} ({label})" if label else t)
    note = str(config.get("portfolio_note") or "").strip()
    if not parts:
        return note or "the companies on the user's watchlist"
    return ", ".join(parts) + (f" - {note}" if note else "")


def relevance_test_prompt(config):
    """The relevance test with THIS user's holdings in it (see above)."""
    return RELEVANCE_TEST_HEADER.format(holdings=portfolio_brief(config))
# Near-duplicate detection: two items for the same ticker whose titles share
# this much of their token sets are the SAME story from different outlets.
STORY_JACCARD_MIN = 0.6
STORY_CONTAINMENT_MIN = 0.82
# Duplicate PURGE threshold (browsing hygiene only - never the digest).#
# The live gate above is deliberately strict because it also decides what may
# occupy a digest seat, where a false positive silently drops real news. The
# cost of that strictness is that a reworded headline for the same event still
# lands in the database twice:
#     "Citi expects Fed to hike in September, cut before mid-2027"
#     "Citi forecasts September Fed hike, then cuts by 2027"
#   jaccard 0.400, containment 0.571 -> under both live thresholds, never merged
# The JPMorgan story from the same batch scores 0.429 at worst, so ~0.55
# separates "same story reworded" from "different story, same topic".
# Used only by --purge-duplicates, which runs on stored rows by explicit
# command, so digest behaviour is untouched.
DUP_PURGE_SIMILARITY = 0.55

# ---------------------------------------------------------------------------
# Junk CONTENT (not junk hosts): pages that exist to be found, not to inform
# ---------------------------------------------------------------------------
# A live archive review found these on top of the world-news noise:
#
#   "Stockholder Alert: Robbins LLP Informs Investors of the Qfin Holdings Class
#    Action" / "Deadline Soon: Qfin Holdings Shareholders Who Lost Money Urged
#    To ..." / "QFIN Class Action Notice: Sued for Securities Fraud"
#        -> claim-farming by law firms. Mass-published for EVERY US-listed ADR
#           after any price drop, they say nothing about the business, and they
#           were scoring 7 and reaching the digest.
#   "Lufax Holding (LU) Stock Price, News, Quote & History - Yahoo Finance" /
#    "... Stock Valuation, Peer Comparison & Price Target" / "... Reaches New
#    1-Year Low" / "... Stock Holds Ground As Ownership Shifts"
#        -> quote/valuation/template pages, not news.
#
# These are title-level patterns because the spam IS the title. Deliberately
# narrow: an analyst action ("Morgan Stanley cuts QFIN price target") is real
# news and must survive, so bare "price target" is NOT here.
JUNK_CONTENT_PATTERNS = (
    r"class action", r"stockholder alert", r"shareholder alert",
    r"investors? (?:with losses|may seek|encouraged|urged)",
    r"shareholders? (?:who lost|urged|encouraged)",
    r"deadline (?:soon|approaching|reminder)", r"lead plaintiff",
    r"law offices? of", r"\bllp\b", r"law firm", r"\blaw\s+group\b",
    r"\bsbs law\b", r"opportunity to lead", r"stockholder reminder",
    r"shareholder reminder", r"securities fraud (?:class action|lawsuit)",
    r"encouraged to (?:contact|secure)", r"shareholder rights",
    r"reminds investors", r"investigation on behalf of",
    r"集体诉讼|集體訴訟", r"投资者索赔|投資者索賠", r"首席原告",
    r"律师事务所|律師事務所",
    r"\bpomerantz\b", r"levi\s*&\s*korsinsky", r"\brosen law\b",
    r"\bbronstein\b", r"\bglancy\b", r"\bschall law\b", r"\bkessler topaz\b",
    r"faruqi\s*&\s*faruqi", r"\bkaplan fox\b", r"\brobbins geller\b",
    # Quote / valuation / template pages.
    r"stock price,? news,? quote", r"quote & history", r"stock valuation",
    r"peer comparison", r"consensus (?:target|price target|rating)",
    r"stock forecast & analyst predictions", r"stock price prediction",
    r"analyst ratings,? estimates", r"insider ownership (?:&|and) holdings",
    r"institutional (?:ownership|holdings) (?:&|and) major shareholders",
    r"recent insider transactions", r"company profile\s*(?:&|and)\s*facts",
    r"filings\s*(?:&|and)\s*announcements\s*\|",
    r"stock analysis,\s*research,\s*financials",
    r"\bincome statement\b", r"\bbalance sheet\b",
    r"\bcash flow(?:\s+statement|\s*[-–—|])", r"\btechnical analysis\b",
    # Chinese quote/profile/discussion/screener template pages (DeepSeek / Xueqiu):
    # "乐信(LX)_个股概览_...", "陆控(LU)_陆控怎么样 - 热门讨论 - 雪球",
    # "乐信（LX）财务排雷：1项红灯", "元保（YB）机构持股与主要股东".
    r"个股概览|個股概覽", r"实时行情|實時行情", r"走势图|走勢圖",
    r"行情走势|行情走勢", r"公司资料|公司資料",
    r"公司概况|公司概況", r"财务概况|財務概況", r"热门讨论|熱門討論",
    r"怎么样\s*[-–—]", r"财务排雷|財務排雷", r"机构持股与主要股东|機構持股與主要股東",
    # Chinese daily closing-price bot recaps (Stockstar / Sina newbd):
    # "陆金所控股（LU.US）11月30日收盘报7.23美元/股，涨5.24%",
    # "乐信收涨5.9%，成交额43.8万美元".
    r"收盘(?:报|涨|跌|收平).*?(?:[%％]|美元|港元|元/股)",
    r"收(?:涨|跌)\s*[\d.]+\s*[%％].*成交额",
    # Forex-broker SEO scraper clones recycling the same China fintech pieces:
    # "...-ATFX外汇平台官网", "...-EBC外汇官网", "...-IG外汇官网".
    r"[-–—]\s*(?:atfx|ebc|ig|tickmill|vantage|fxpro|ec\s*markets|xm|exness|"
    r"ic\s*markets|pepperstone|avatrade)[^\s]{0,16}(?:外汇|外匯|官网|官網|平台)",
    # Profile / quote pages the new DeepSeek fan-out surfaced for quiet names.
    r"公司做什麼|公司做什么", r"首页概览|首頁概覽", r"过往股价|過往股價",
    r"公司简介|公司簡介", r"公司概览|公司概覽",
    r"stock price ?& ?overview", r"quote and record", r"historical prices",
    r"股价、新闻、报价|股價、新聞、報價", r"^[0-9]{4,5}\.hk",
    # A bare "Company (TICKER)" title and an F10 fact sheet are quote pages,
    # not news. DeepSeek's index returns both for a quiet name (measured:
    # "元保 (YB)" and "元保_F10"), and they were being stored at importance 2.
    r"^\S+\s*\([a-z0-9.\-]{1,6}\)\s*$", r"(?<![a-z0-9])f10(?![a-z0-9])",
    r"reaches? new (?:1|one)-year (?:low|high)",
    r"(?:sets|hits?) new (?:12|twelve)-month (?:low|high)",
    r"stock (?:holds|holding) (?:ground|steady)",
    r"here'?s what happened", r"stock price today",
    # US auto-generated filler (Zacks/Yahoo/MarketBeat/Motley Fool/Simply Wall St).
    r"what you should know", r"shares? (?:sold|bought|acquired|purchased) by",
    r"(?:gains?|falls?|slides?|rises?|drops?|jumps?) as (?:the )?market",
    r"stock price (?:down|up|falls?|rises?|jumps?|drops?|slides?)",
    r"should you (?:buy|sell|hold)", r"time to (?:buy|sell)",
    r"should value investors buy", r"\b3 key takeaways\b",
    r"why is .{1,60} stock (?:rising|falling|moving|up|down) today",
    r"analysts offer insights on",
    r'stock now rated ["\'“]?[a-z][a-z\s-]{1,20}["\'”]? by',
    r"may be below fair value",
    r"press releases?$", r"earnings calendar for", r"options chain",
)


def is_junk_content(text):
    """
    True for claim-farming / quote-page filler that is not news about a company.

    Applied to the TITLE (plus title_en) only: the spam is the headline itself,
    and matching a snippet would drop real articles that merely quote a law
    firm or link a price page.
    """
    if not text:
        return False
    low = str(text).lower()
    if any(re.search(p, low, re.IGNORECASE) for p in JUNK_CONTENT_PATTERNS):
        return True
    # Bare quote pages wrapped with an outlet tail, e.g.
    # "Lufax Holding Ltd (0VU2.F) - Yahoo! Finance Canada".
    stripped = re.sub(r"\s+[-–—|]\s+[^-–—|]{2,40}$", "", low).strip()
    if stripped and re.fullmatch(r"[^()]{2,60}\([a-z0-9.:_\-]{2,14}\)", stripped):
        return True
    return False
# How many of a ticker's already-pushed titles the mechanical repeat gate
# compares a new candidate against.
PUSH_REPEAT_HISTORY = 160
PUSH_REPEAT_JACCARD = 0.62
# Event-level guard window: a corporate event (an earnings release for a given
# fiscal period, an EGM, a dividend) is pushed ONCE, and every later article
# about that same event is suppressed for this many days. 0 disables the event
# guard (the per-story repeat gate still applies). Configurable:
# event_repeat_window_days.
EVENT_REPEAT_WINDOW_DAYS = 7
# Local-time anchor for a date-only publish date (see _is_date_only).
NOON_HOUR = 12


def _is_date_only(s):
    """True for 'YYYY-MM-DD' / 'YYYY/MM/DD' (no time component) strings.

    Search APIs (EXA, Tavily) often return a date with no time. Parsing that
    as midnight invents an exact time that the source never gave - which then
    drives the freshness gates and the 📅 date in the digest. We anchor
    date-only values at noon of that local day instead: still honest to the
    day, and never 'yesterday' because of a timezone shift.
    """
    s = str(s or "").strip()
    return bool(re.fullmatch(r"\d{4}[-/]\d{2}[-/]\d{2}", s))


_NAMED_TZ_OFFSETS = {
    "UTC": timezone.utc,
    "GMT": timezone.utc,
    "UT": timezone.utc,
    "EDT": timezone(timedelta(hours=-4)),
    "EST": timezone(timedelta(hours=-5)),
    "CDT": timezone(timedelta(hours=-5)),
    "CST": timezone(timedelta(hours=-6)),
    "MDT": timezone(timedelta(hours=-6)),
    "MST": timezone(timedelta(hours=-7)),
    "PDT": timezone(timedelta(hours=-7)),
    "PST": timezone(timedelta(hours=-8)),
    "HKT": timezone(timedelta(hours=8)),
    "SGT": timezone(timedelta(hours=8)),
}


def _parse_pub(s, naive_tz=EASTERN):
    """
    Parse a publish-date string to an aware datetime (Eastern), or None.
    Handles the formats the sources actually emit:
      - ISO 8601 with or without fractional seconds, 'Z' or offsets
        (Tavily: 2026-08-15T10:22:33.123Z)
      - 'YYYY-MM-DD HH:MM:SS' / 'YYYY-MM-DD' / 'YYYY/MM/DD ...' / 'YYYY/MM/DD'
      - RFC 822 / RFC 1123 (Google News RSS: 'Sat, 15 Aug 2026 05:00:00 GMT')
    Naive dates are assumed to be 'naive_tz' (Eastern by default; Chinese
    sources pass Asia/Shanghai - see _zh_date_to_et). A DATE-ONLY value is
    anchored at 12:00 local rather than midnight (see _is_date_only).
    """
    if not s:
        return None
    s = str(s).strip()
    date_only = _is_date_only(s)
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=naive_tz)
            if date_only:
                dt = dt.replace(hour=NOON_HOUR, minute=0, second=0, microsecond=0)
        return dt.astimezone(EASTERN)
    except Exception:
        pass
    # RFC 822 / RFC 1123 (handles numeric offsets + standard zone names like
    # GMT/UTC/EDT/EST/PDT/PST even on a UTC Linux VM where strptime("%Z") fails).
    if "," in s:
        try:
            from email.utils import parsedate_to_datetime
            dt = parsedate_to_datetime(s)
            if dt is not None:
                if dt.tzinfo is None:
                    tz_tok = s.split()[-1].upper()
                    dt = dt.replace(tzinfo=_NAMED_TZ_OFFSETS.get(tz_tok, naive_tz))
                return dt.astimezone(EASTERN)
        except Exception:
            pass
        # Fallback for RFC-like strings with named tz abbreviations strptime
        # rejects on a UTC VM (e.g., "Sat, 15 Aug 2026 05:00:00 PDT").
        m_tz = re.match(r"^(.+?)\s+([A-Za-z]{2,4})$", s)
        if m_tz and m_tz.group(2).upper() in _NAMED_TZ_OFFSETS:
            tz_obj = _NAMED_TZ_OFFSETS[m_tz.group(2).upper()]
            for fmt in ("%a, %d %b %Y %H:%M:%S", "%d %b %Y %H:%M:%S"):
                try:
                    dt = datetime.strptime(m_tz.group(1).strip(), fmt).replace(tzinfo=tz_obj)
                    return dt.astimezone(EASTERN)
                except Exception:
                    continue
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d",
                # Numeric offsets BEFORE the named-zone form: strptime drops the
                # zone for %Z and returns a naive datetime, which used to be
                # stamped with naive_tz - so every Tavily "… GMT" timestamp was
                # stored 4-5 hours in the FUTURE.
                "%a, %d %b %Y %H:%M:%S %z",
                "%a, %d %b %Y %H:%M:%S %Z",
                "%a, %d %b %Y %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z",
                "%Y-%m-%dT%H:%M:%SZ"):
        try:
            dt = datetime.strptime(s, fmt)
            if dt.tzinfo is None:
                tz = naive_tz
                if fmt.endswith("%Z"):
                    tz_tok = s.split()[-1].upper()
                    tz = _NAMED_TZ_OFFSETS.get(tz_tok, tz)
                dt = dt.replace(tzinfo=tz)
                if date_only:
                    dt = dt.replace(hour=NOON_HOUR, minute=0, second=0)
            return dt.astimezone(EASTERN)
        except Exception:
            continue
    return None


def _pub_before_since(raw_date, pub_dt, since_dt):
    """
    True when an item's publish time is strictly older than `since_dt`.

    DATE-ONLY strings (SEC filing_date, URL-extracted dates, date-only Tavily
    hits) are anchored at 12:00 ET by _parse_pub. Comparing 12:00 ET against an
    evening run's `since_dt` (e.g. 17:00 ET on the same day) dropped EVERY
    after-hours filing as older_than_delta. For date-only values, compare by
    calendar day instead - the `seen` ledger prevents same-day duplicates.
    """
    if since_dt is None or pub_dt is None:
        return False
    if _is_date_only(raw_date):
        return pub_dt.astimezone(EASTERN).date() < since_dt.astimezone(EASTERN).date()
    return pub_dt < since_dt

# ---------------------------------------------------------------------------
# File helpers
# ---------------------------------------------------------------------------
_READ_ERRORS = {}


def _read_json(path, default):
    """
    Read one JSON file, tolerating a UTF-8 BOM and NEVER failing silently.

    `encoding="utf-8-sig"` matters on Windows: PowerShell 5.1, VS Code's
    "UTF-8 with BOM" and older Notepad all write a BOM, and plain utf-8 makes
    json.load raise. The old code swallowed that and returned {} - so a valid
    config file looked EMPTY, the run printed "No config_local.json found.",
    and the panel showed blank fields that one upload then wrote back over the
    real watchlist and keys.
    """
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception as exc:
        _READ_ERRORS[path] = str(exc)
        print(f"  [error] could not read {os.path.basename(path)}: {exc} "
              f"- using defaults for this file", file=sys.stderr)
        return default


def _write_json(path, data):
    """Atomic write: unique temp file, then os.replace.

    The temp name MUST be unique. It used to be a fixed "<path>.tmp", and three
    paths can write the same file (the cron run, --rediscover and the panel's
    read-only introspection): two writers sharing that name can publish each
    other's half-written buffer, and _read_json swallows the parse error and
    returns {} - which silently resets company_lookup.json and re-buys discovery
    for every ticker. cloud_manager._write_json already uses mkstemp for exactly
    this reason."""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-write-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _cfg_int(config, key, default):
    """Safe int() for config values - a hand-edited non-numeric value must
    not crash the whole run (falls back to the default instead)."""
    try:
        return int(config.get(key, default))
    except Exception:
        return default


def load_config():
    return _read_json(CONFIG_FILE, {})


def load_secrets():
    return _read_json(SECRETS_FILE, {})


# ---------------------------------------------------------------------------
# Run history (same pattern as the cloud price monitor)
# ---------------------------------------------------------------------------
def load_run_history():
    records = _read_json(RUN_HISTORY_FILE, [])
    return records if isinstance(records, list) else []


def append_run_record(record):
    if NO_WRITE:
        return
    try:
        records = load_run_history()
        records.insert(0, record)
        records = records[:RUN_HISTORY_LIMIT]
        _write_json(RUN_HISTORY_FILE, records)
    except Exception as exc:
        print(f"  [error] could not write run history: {exc}", file=sys.stderr)


# How many consecutive empty runs before a source is called broken rather than
# quiet. A source returning nothing looks identical to a quiet news day, and a
# source that has been silently empty for weeks shows green badges everywhere.
SOURCE_SILENT_RUNS = 5

# Quiet-run heartbeat. A run that finds nothing and a run that never happened
# look IDENTICAL from the phone: both are silence. When two scheduled runs in a
# row deliver nothing, that silence stops being evidence of health, so one short
# line is sent to say the pipeline is alive and the news is just thin.
# `heartbeat_after_quiet_runs` = how many consecutive zero-delivery runs trigger
# it (0 disables); `heartbeat_reminder_every` = if the quiet stretch continues,
# remind every N runs (so an outage can't hide behind "it's just quiet" forever)
# without a message after every single run.
HEARTBEAT_AFTER_QUIET_RUNS = 2
HEARTBEAT_REMINDER_EVERY = 4


def quiet_run_streak(history, status="ran", sent=0):
    """
    Consecutive completed runs that delivered nothing, counting THIS one.

    Only successful runs count. A run recorded as error/interrupted means we do
    not know whether anything arrived, so it ENDS the streak rather than being
    reported as "quiet" - a failed delivery must never look like a quiet day.
    History is newest-first (append_run_record inserts at 0).
    """
    if status != "ran" or (sent or 0) > 0:
        return 0
    streak = 1
    for rec in history or []:
        if rec.get("status") != "ran" or (rec.get("sent_items") or 0) > 0:
            break
        streak += 1
    return streak


def heartbeat_due(history, status="ran", sent=0,
                  after=HEARTBEAT_AFTER_QUIET_RUNS,
                  every=HEARTBEAT_REMINDER_EVERY):
    """
    True when this quiet streak has earned a heartbeat message.

    State-based rather than "every Nth run": if no heartbeat has been sent yet in
    the current quiet streak it fires as soon as the threshold is met - including
    when the feature is deployed mid-stretch, so a user who is already wondering
    why the phone is silent gets an answer on the next run. Once it has fired, the
    next one waits `every` runs, so a long quiet stretch is a reminder twice a
    week, not a message after every run.
    """
    if after <= 0 or status != "ran" or (sent or 0) > 0:
        return False
    quiet = 0
    for rec in history or []:
        if rec.get("status") != "ran" or (rec.get("sent_items") or 0) > 0:
            break
        if rec.get("heartbeat_sent"):
            return quiet >= max(1, every)
        quiet += 1
    return quiet + 1 >= after


_MONTH_ABBR = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _friendly_run_time(stamp):
    """'2026-10-21 09:15:10 EDT' -> '21 Oct 09:15 ET' (history is already ET)."""
    try:
        d = datetime.strptime(str(stamp or "")[:19], "%Y-%m-%d %H:%M:%S")
        return f"{d.day} {_MONTH_ABBR[d.month - 1]} {d.strftime('%H:%M')} ET"
    except Exception:
        return str(stamp or "?")


def build_quiet_heartbeat(record, streak, history, label=""):
    """The heartbeat text: what ran, what it found, and when you last heard from it."""
    when = _friendly_run_time(record.get("timestamp"))
    if label and label != "manual":
        when += f" ({label})"
    lines = [
        f"\u2705 PortfolioNewsUpdater is alive \u2014 {streak} quiet runs in a row.",
        "",
        f"{when}: {record.get('new_items') or 0} new candidate(s) across "
        f"{record.get('tickers_checked') or 0} ticker(s), 0 pushed "
        f"(repeats, duplicates or below the push bar).",
    ]
    last = next((r for r in (history or [])
                 if (r.get("sent_items") or 0) > 0), None)
    if last:
        lines.append(f"Last delivery: {_friendly_run_time(last.get('timestamp'))} "
                     f"\u2014 {last.get('sent_items')} item(s).")
    else:
        lines.append("No delivery recorded yet.")
    stats = record.get("source_stats") or {}
    if stats:
        answered = sum(1 for s in stats.values() if (s or {}).get("fetched"))
        failed = sorted(n for n, s in stats.items() if (s or {}).get("failed"))
        src = f"Sources: {answered}/{len(stats)} returned items"
        src += f", {len(failed)} failed ({', '.join(failed[:4])})." \
            if failed else ", none failed."
        lines.append(src)
    lines += ["",
              "Nothing to fix \u2014 the scheduled runs completed; it is just a "
              "quiet news stretch. Runs continue at 00:00 / 09:15 ET, Mon\u2013Fri."]
    return "\n".join(lines)


def maybe_send_quiet_heartbeat(record, config, token, chat_id, label="",
                               dry_run=False):
    """
    Send the heartbeat when the quiet streak has earned one.

    Sent as PLAIN TEXT on purpose: there is no article title or URL in it to
    escape, so nothing in a headline can make Telegram reject the one message
    that proves the bot is alive. It marks no news row as pushed and writes
    nothing to the push ledger - it is a status line, not a digest.
    """
    after = _cfg_int(config, "heartbeat_after_quiet_runs",
                     HEARTBEAT_AFTER_QUIET_RUNS)
    every = _cfg_int(config, "heartbeat_reminder_every",
                     HEARTBEAT_REMINDER_EVERY)
    if after <= 0 or label == "manual":
        return False
    history = load_run_history()
    streak = quiet_run_streak(history, record.get("status"),
                              record.get("sent_items") or 0)
    if not heartbeat_due(history, record.get("status"),
                         record.get("sent_items") or 0, after, every):
        return False
    message = build_quiet_heartbeat(record, streak, history, label)
    if dry_run:
        print("\n" + "=" * 60)
        print("DRY RUN - quiet-run heartbeat (would be sent to Telegram):")
        print("=" * 60)
        print(message)
        print("=" * 60)
        return False
    if not (token and chat_id):
        print("  Quiet-run heartbeat is due, but Telegram is not configured.")
        return False
    ok, _ = send_telegram(token, chat_id, message, parse_mode="")
    if ok:
        record["heartbeat_sent"] = True
        print(f"  Quiet-run heartbeat sent ({streak} run(s) in a row with no "
              f"delivery).")
    else:
        print("  [warn] Could not send the quiet-run heartbeat.", file=sys.stderr)
    return ok


def source_health_warnings(source_stats, history=None, runs=SOURCE_SILENT_RUNS):
    """
    Sources that fetched items successfully but kept NONE, for several runs.

    Needs real evidence: it reads the stored run history, so it stays quiet until
    at least 'runs'-1 previous runs recorded the same source (older records have
    no `source_stats` field and are ignored rather than counted as zeros).
    """
    history = load_run_history() if history is None else history
    # Run history is newest-first (append_run_record inserts at 0), so the most
    # recent (runs - 1) completed runs are simply its head.
    recent = list(history or [])[:max(0, runs - 1)] if runs > 1 else []
    out = []
    for name, st in sorted((source_stats or {}).items()):
        if st.get("failed") or st.get("fetched"):
            continue                      # producing, or failing loudly
        seen = [((r.get("source_stats") or {}).get(name) or {}) for r in recent]
        # Stay quiet until the full window has recorded this source: otherwise a
        # freshly deployed field would warn on its first run.
        if len(recent) < max(1, runs - 1) or not seen or any(not s for s in seen):
            continue
        if all(s.get("fetched") == 0 and not s.get("failed") for s in seen):
            out.append(f"{name} kept 0 items across {len(seen) + 1} runs - it may be "
                       f"broken (the delta still advances, so nothing is retried).")
    return out


# Progress of the run currently in flight. main() publishes these so the
# top-level crash handler at the bottom of this file can report how far the run
# actually got, instead of writing a row of zeros that reads like "it ran and
# found nothing".
_RUN_START = None      # datetime the run began (ET)
_RUN_RECORD = None     # the live record dict main() is filling in


# ---------------------------------------------------------------------------
# SQLite database: dedup ledger + the real news database
# ---------------------------------------------------------------------------
def _db():
    # WAL lets the panel's --dump-news/--dump-lookup read while a run is
    # writing, and a longer busy timeout avoids SQLITE_BUSY mid-run.
    # In --no-write mode we connect to an in-memory DB so even the file
    # itself is never created/touched.
    conn = sqlite3.connect(":memory:", timeout=30) if NO_WRITE \
        else sqlite3.connect(DB_FILE, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS seen (
            ticker TEXT NOT NULL,
            source TEXT NOT NULL,
            item_hash TEXT NOT NULL,
            title TEXT,
            url TEXT,
            first_seen TEXT,
            PRIMARY KEY (ticker, source, item_hash)
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS last_fetched (
            ticker TEXT NOT NULL,
            source TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (ticker, source)
        )"""
    )
    # The real news database: every item ever fetched is stored here (raw +
    # AI-enriched), so you can browse the last ~3 weeks of news even when it
    # wasn't pushed to Telegram.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS news (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker TEXT NOT NULL,
            source TEXT NOT NULL,
            lang TEXT DEFAULT 'en',
            item_hash TEXT NOT NULL,
            title_raw TEXT,
            title_en TEXT,
            summary TEXT,
            snippet TEXT,
            category TEXT,
            importance INTEGER,
            sentiment TEXT,
            pushed INTEGER DEFAULT 0,
            reason TEXT,
            impact TEXT,
            url TEXT,
            published_at TEXT,
            first_seen TEXT NOT NULL,
            UNIQUE (ticker, source, item_hash)
        )"""
    )
    # Migration for DBs created before the `impact` column existed.
    try:
        conn.execute("ALTER TABLE news ADD COLUMN impact TEXT")
    except Exception:
        pass
    # Migration: how many times an unanalyzed row was re-queued by
    # rescue_orphans (stops a permanently unanalyzable row from looping).
    try:
        conn.execute("ALTER TABLE news ADD COLUMN rescues INTEGER DEFAULT 0")
    except Exception:
        pass
    # Migration: how many outlets carried this EVENT (one row per event now, see
    # the staging table below), and the other outlets' links, so the archive
    # still shows that a story was widely reported without storing 12 rows.
    for _col, _decl in (("sources_count", "INTEGER DEFAULT 1"),
                        ("also_seen", "TEXT"),
                        ("delivery_failed", "INTEGER DEFAULT 0")):
        try:
            conn.execute(f"ALTER TABLE news ADD COLUMN {_col} {_decl}")
        except Exception:
            pass
    # ---------------------------------------------------------------------
    # STAGING: a temporary landing area for everything a run finds
    # ---------------------------------------------------------------------
    # Items used to be inserted into `news` the moment they were fetched, and
    # the AI's same-event judgement (duplicate_of / known_event) was only used
    # to choose what to PUSH. The archive therefore kept every copy: one
    # regulatory announcement from 8 outlets became 8 rows, scored 8 separate
    # times, and the panel could not even show that they were the same story.
    #
    # Now each run stages its finds here, the AI decides which are the same
    # EVENT, and only the canonical item of each event is promoted into `news`.
    # Writing to staging first (rather than holding everything in memory) keeps
    # a crashed run recoverable: leftover rows are promoted unscored on the next
    # run and picked up by rescue_orphans.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS staging (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            ticker TEXT NOT NULL,
            source TEXT NOT NULL,
            lang TEXT DEFAULT 'en',
            item_hash TEXT NOT NULL,
            title_raw TEXT,
            snippet TEXT,
            url TEXT,
            published_at TEXT,
            first_seen TEXT,
            promoted INTEGER DEFAULT 0
        )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_staging_run ON staging (run_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_staging_promoted "
                 "ON staging (promoted, first_seen)")
    # The repeat gate's memory: one row per story actually PUSHED per ticker,
    # so a re-report of the same event (new URL, different outlet, days later)
    # cannot be pushed twice even when the AI does not spot it. This is the
    # mechanical backstop for "I already read this".
    conn.execute(
        """CREATE TABLE IF NOT EXISTS pushed_stories (
            ticker TEXT NOT NULL,
            story_key TEXT NOT NULL,
            title TEXT,
            pushed_at TEXT NOT NULL,
            event_key TEXT,
            PRIMARY KEY (ticker, story_key)
        )"""
    )
    # Migration: the event-level key (ticker + category + fiscal period), so
    # one earnings release can only ever be pushed once.
    try:
        conn.execute("ALTER TABLE pushed_stories ADD COLUMN event_key TEXT")
    except Exception:
        pass
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pushed_event "
                 "ON pushed_stories (ticker, event_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_news_first_seen ON news (first_seen)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_news_ticker ON news (ticker)")
    return conn


# Event-level guard: a corporate EVENT (an earnings release for a given fiscal
# period, a shareholder vote, a convertible-note extension) is news ONCE. Every
# later article about it - a different outlet, a translated headline, an
# analyst write-up - is coverage, not news, and is what made the digest feel
# like it was repeating itself for days.
#
# The period is taken from the title when stated (explicitly or as a period-end
# date), never guessed from the clock, so last quarter's report cannot block
# this quarter's.
_CN_NUM = {"一": "1", "二": "2", "三": "3", "四": "4"}
_ORD_Q = {"first": "1", "second": "2", "third": "3", "fourth": "4"}


def _norm_cn_num(s):
    """'二' -> '2' so Chinese and English phrasings of a quarter agree."""
    return _CN_NUM.get(str(s), str(s))


_EVENT_PERIOD_PATTERNS = [
    # Q2 2026 / 2Q26 / 2Q 2026 / 2026 Q2 / 2026年(第)二季度 / 第二季度
    (r"\b(?:Q|q)([1-4])\s*(?:FY)?\s*(20\d{2})\b",
     lambda m: f"{m.group(2)}Q{m.group(1)}"),
    (r"\b([1-4])(?:Q|q)\s*(?:FY)?\s*(?:20)?(\d{2})\b",
     lambda m: f"20{m.group(2)}Q{m.group(1)}"),
    (r"\b(20\d{2})\s*(?:FY)?\s*(?:Q|q)([1-4])\b",
     lambda m: f"{m.group(1)}Q{m.group(2)}"),
    (r"(20\d{2})\s*年\s*第?\s*([一二三四1-4])\s*季度",
     lambda m: f"{m.group(1)}Q{_norm_cn_num(m.group(2))}"),
    (r"第\s*([一二三四1-4])\s*季度",
     lambda m: f"Q{_norm_cn_num(m.group(1))}"),
    # English ordinals: 'Second Quarter 2026' / 'Second-Quarter 2026'
    (r"\b(second|third|fourth|first)[\s-]*quarter\b.{0,24}?(20\d{2})",
     lambda m: f"{m.group(2)}Q{_ORD_Q[m.group(1).lower()]}"),
    (r"\b(20\d{2})\b.{0,24}?\b(second|third|fourth|first)[\s-]*quarter\b",
     lambda m: f"{m.group(1)}Q{_ORD_Q[m.group(2).lower()]}"),
    # H1 2026 / 上半年 / 2026年上半年
    (r"\bH([12])\s*(20\d{2})\b", lambda m: f"{m.group(2)}H{m.group(1)}"),
    (r"(20\d{2})\s*年\s*上半年", lambda m: f"{m.group(1)}H1"),
    (r"上半年", lambda m: "H1"),
    # FY2026 / 全年 / 年度
    (r"\bFY\s*(20\d{2})\b", lambda m: f"{m.group(1)}FY"),
    (r"(20\d{2})\s*年\s*全年度?", lambda m: f"{m.group(1)}FY"),
    (r"全年度|全年业绩|年度业绩", lambda m: "FY"),
    # A period END date is an explicit, unambiguous fiscal marker
    # (2026-06-30 == Q2 2026 for a calendar-year filer). Both the numeric and
    # the month-name form are handled - "for the quarter ended June 30, 2026"
    # is the single most common earnings-release phrasing there is.
    (r"20(\d{2})[-/年]\s*0?6[-/月]\s*30", lambda m: f"20{m.group(1)}Q2"),
    (r"20(\d{2})[-/年]\s*0?3[-/月]\s*31", lambda m: f"20{m.group(1)}Q1"),
    (r"20(\d{2})[-/年]\s*0?9[-/月]\s*30", lambda m: f"20{m.group(1)}Q3"),
    (r"20(\d{2})[-/年]\s*12[-/月]\s*31", lambda m: f"20{m.group(1)}Q4"),
    (r"\b(june|jun)\s*30,?\s*(20\d{2})",
     lambda m: f"{m.group(2)}Q2"),
    (r"\b(march|mar)\s*31,?\s*(20\d{2})",
     lambda m: f"{m.group(2)}Q1"),
    (r"\b(september|sept|sep)\s*30,?\s*(20\d{2})",
     lambda m: f"{m.group(2)}Q3"),
    (r"\b(december|dec)\s*31,?\s*(20\d{2})",
     lambda m: f"{m.group(2)}Q4"),
]
_ORD_Q = {"first": "1", "second": "2", "third": "3", "fourth": "4"}
# ORDER MATTERS: the first matching pattern names the event, so a specific
# event must come before a general one ("...EGM to Extend Convertible Notes"
# is a convertible-note event, not a generic EGM).
_EVENT_NAME_PATTERNS = [
    # NOTE: `\bresults\b` and the Chinese interim/annual-report words matter.
    # Without them the commonest real phrasings produced NO event key at all -
    # "Qifu Technology Q3 2026 Results", "…2Q26 Results", 乐信中报, 上半年业绩 -
    # so the same quarter could be pushed again and again from different outlets
    # whenever the token-similarity fallback also missed (verified 2026-10-07).
    (r"earnings call|earnings results|financial results|quarter(?:ly)? ended|"
     r"results for the (?:quarter|year|period)|full[- ]year results|"
     r"\bresults\b|"
     r"季度业绩|业绩电话会议|业绩发布|财报|年度业绩|业绩公告|业绩说明会|"
     r"中期业绩|业绩报告|中报|半年报|半年度业绩|上半年业绩|全年业绩|年报|"
     r"年度报告|业绩快报|业绩预告|净利润",
     "earnings"),
    (r"converts?ible (?:notes?|bond)|可转换(?:债券|票据)", "connote"),
    (r"share (?:issuance|placement)|配股|增发|供股", "shareissue"),
    (r"dividend|分红|派息", "dividend"),
    (r"share repurchase|buyback|回购", "buyback"),
    (r"extraordinary general meeting|\bEGM\b|临时股东大会|股东特别大会", "egm"),
]


def _event_period(title):
    """('2026Q2' | 'H1' | 'FY' | None) - the fiscal period stated in a title."""
    # Chinese sources mix full-width （）／， with ASCII (a Chinese headline can
    # carry "（Lufax Holding Ltd. 2026 Q2 Results）"). Fold the full-width forms
    # to ASCII first, or the period patterns silently miss.
    title = (title or "").translate(str.maketrans("（）［］，／：", "()[],/:"))
    for pat, fmt in _EVENT_PERIOD_PATTERNS:
        m = re.search(pat, title, re.IGNORECASE)
        if m:
            return fmt(m)
    return None


def event_key(item):
    """
    A stable key for the corporate EVENT behind an item, or None.

    Combines the category (earnings / egm / dividend ...) with the fiscal
    period when the title states one. None means "this item is not a recurring
    corporate event", so the event guard steps aside and only the per-story
    repeat gate applies.
    """
    hay = " ".join(str(item.get(k) or "") for k in ("title", "title_en"))
    for pat, name in _EVENT_NAME_PATTERNS:
        if re.search(pat, hay, re.IGNORECASE):
            period = _event_period(hay)
            return f"{name}:{period}" if period else name
    return None


def canonical_url(item):
    """
    The real article URL behind a Google News RSS link, when recoverable.

    Google News wraps links as news.google.com/rss/articles/CBMi<opaque>. The
    LEGACY format embedded the target URL in that base64 protobuf, and this
    decodes it. The CURRENT format is an opaque id (verified: 0 of 40 sampled
    payloads contained an http(s) URL), whose target is only obtainable by
    calling news.google.com - so there we fall back to ''.
    """
    url = str(item.get("url") or "").strip()
    if "news.google.com" not in url or "/articles/" not in url:
        return ""
    try:
        seg = url.split("/articles/", 1)[1].split("?", 1)[0].split("/", 1)[0]
        seg += "=" * (-len(seg) % 4)
        raw = base64.urlsafe_b64decode(seg)
    except Exception:
        return ""
    # Printable ASCII URL bytes only: excludes protobuf varint/tag high bytes
    # (\x7f-\xff) that otherwise decode into trailing \ufffd garbage.
    found = re.findall(rb"https?://[^\s\"'<>\x00-\x1f\x7f-\xff]{6,600}", raw)
    if not found:
        return ""
    return max(found, key=len).decode("utf-8", "replace").rstrip("\\\x01\x02\x03 ")


def story_key(item):
    """
    Stable key for the repeat gate.

    Preference order:
      1. the canonical URL when the real target is recoverable (uses the SAME
         'u:' prefix as a direct URL so Google News and direct links match);
      2. domain + normalised title when the feed told us the origin outlet -
         this is what lets a Google News link and the outlet's own article
         resolve to the same key via _story_keys();
      3. the raw URL;
      4. a hash of the normalised title, so a re-published story under a new URL
         still matches by headline.
    """
    canon = canonical_url(item)
    if canon:
        return "u:" + hashlib.sha256(canon.lower().encode("utf-8")).hexdigest()[:32]
    title = _clean_title(item.get("title", ""))
    domain = _domain_of(item.get("origin") or "")
    if domain and title:
        return "d:" + hashlib.sha256(
            (domain + "|" + title).encode("utf-8")).hexdigest()[:32]
    url = str(item.get("url") or "").strip()
    if url:
        return "u:" + hashlib.sha256(url.lower().encode("utf-8")).hexdigest()[:32]
    return "t:" + hashlib.sha256(title.encode("utf-8")).hexdigest()[:32]


def _story_keys(item):
    """Primary story_key plus any domain+title alias key for cross-source matching."""
    keys = [story_key(item)]
    title = _clean_title(item.get("title", ""))
    url = canonical_url(item) or str(item.get("url") or "").strip()
    domain = _domain_of(item.get("origin") or "")
    if not domain and url and "news.google.com" not in url.lower():
        domain = _domain_of(url)
    if domain and title:
        dk = "d:" + hashlib.sha256(
            (domain + "|" + title).encode("utf-8")).hexdigest()[:32]
        if dk not in keys:
            keys.append(dk)
    return keys


def _domain_of(url):
    """Lower-cased host of a URL ('' when there is none)."""
    m = re.match(r"https?://([^/]+)", str(url or "").strip(), re.IGNORECASE)
    if not m:
        return ""
    return m.group(1).lower().removeprefix("www.")


def record_pushed_stories(conn, items, now=None):
    """Remember the stories just pushed (the repeat AND event gates' memory)."""
    if NO_WRITE or conn is None or not items:
        return
    stamp = (now or datetime.now(EASTERN)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        for it in items:
            # Store the ORIGINAL headline: the repeat gate compares tokens
            # against it next run, and the AI's English translation of a
            # Chinese headline carries far fewer comparable tokens.
            conn.execute(
                "INSERT OR REPLACE INTO pushed_stories "
                "(ticker, story_key, title, pushed_at, event_key) VALUES (?,?,?,?,?)",
                (it.get("ticker", ""), story_key(it),
                 (it.get("title") or it.get("title_en") or "")[:300], stamp,
                 event_key(it)))
        conn.commit()
    except Exception as exc:
        print(f"  [warn] could not record pushed stories: {exc}", file=sys.stderr)


def _story_already_pushed(conn, item, now, event_window_days=None):
    """
    Has this story - or the corporate EVENT behind it - already gone out for
    this ticker?

    Three checks, cheapest first:
      1. the exact story key (same URL, or same normalised headline);
      2. the EVENT key: one earnings release / EGM / dividend for a given
         fiscal period is pushed ONCE, however many outlets later write it up
         under their own URL and wording;
      3. token overlap against recent pushed headlines (near-identical
         re-writes in the same language).
    """
    ticker = item.get("ticker", "")
    try:
        keys = _story_keys(item)
        marks = ",".join("?" * len(keys))
        row = conn.execute(
            f"SELECT 1 FROM pushed_stories WHERE ticker=? AND story_key IN ({marks})",
            (ticker, *keys)).fetchone()
        if row:
            return True
        # (2) Event-level guard.
        if event_window_days is None:
            event_window_days = EVENT_REPEAT_WINDOW_DAYS
        ev = event_key(item)
        if ev and event_window_days > 0:
            ev_cutoff = (now - timedelta(days=event_window_days)) \
                .strftime("%Y-%m-%d %H:%M:%S")
            row = conn.execute(
                "SELECT 1 FROM pushed_stories WHERE ticker=? AND event_key=? "
                "AND pushed_at >= ?", (ticker, ev, ev_cutoff)).fetchone()
            if row:
                item["_event_repeat"] = ev
                return True
        # (3) Headline-similarity fallback.
        cutoff = (now - timedelta(days=NEWS_RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
        rows = conn.execute(
            "SELECT title FROM pushed_stories WHERE ticker=? AND pushed_at >= ? "
            "ORDER BY pushed_at DESC LIMIT ?",
            (ticker, cutoff, PUSH_REPEAT_HISTORY)).fetchall()
    except Exception:
        return False
    raw_new = item.get("title") or item.get("title_en") or ""
    tok_new = item.get("_story_tokens") or story_tokens(raw_new)
    if not tok_new:
        return False
    for (title,) in rows:
        old_title = title or ""
        if _conflicting_symbols(raw_new, old_title):
            continue
        known = story_tokens(old_title)
        if not known:
            continue
        if _opposite_polarity(tok_new, known) or _conflicting_actors(tok_new, known):
            continue
        if _jaccard(tok_new, known) >= PUSH_REPEAT_JACCARD:
            return True
    return False


def get_last_fetched(conn, ticker, source):
    """Return the last-fetched timestamp for this ticker/source, or None."""
    cur = conn.execute(
        "SELECT fetched_at FROM last_fetched WHERE ticker=? AND source=?",
        (ticker, source),
    )
    row = cur.fetchone()
    return row[0] if row else None


def set_last_fetched(conn, ticker, source, when):
    """Record that this ticker/source was fetched at 'when' (ISO string)."""
    if NO_WRITE:
        return
    conn.execute(
        "INSERT OR REPLACE INTO last_fetched (ticker, source, fetched_at) VALUES (?,?,?)",
        (ticker, source, when),
    )
    conn.commit()


def item_hash(source, item_id, title=None):
    """
    A stable hash for an item so we can detect what's new vs already seen.

    Hashes on source + item_id (the URL / accession / link), NOT the title.
    """
    raw = f"{source}|{item_id}".strip().lower()
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _hash_of(item):
    """
    Hash for an item DICT. Rescued orphan rows carry their original hash in
    '_hash' (the raw item id behind it is not reconstructible from the DB),
    everything else hashes from source + id as usual.
    """
    h = item.get("_hash")
    return h if h else item_hash(item["source"], item["id"], item.get("title", ""))


def is_new(conn, ticker, source, item_id, title):
    """Return True if this item has not been seen before."""
    h = item_hash(source, item_id, title)
    cur = conn.execute(
        "SELECT 1 FROM seen WHERE ticker=? AND source=? AND item_hash=?",
        (ticker, source, h),
    )
    return cur.fetchone() is None


def mark_seen(conn, ticker, source, item_id, title, url):
    if NO_WRITE:
        return
    h = item_hash(source, item_id, title)
    now = datetime.now(EASTERN).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT OR IGNORE INTO seen (ticker, source, item_hash, title, url, first_seen) "
        "VALUES (?,?,?,?,?,?)",
        (ticker, source, h, title, url, now),
    )
    conn.commit()


# A US-style ticker symbol. Used to decide whether EDGAR is worth a request at
# all: a Hong Kong, Shanghai, Tokyo or London symbol has no US filings.
#
# The dot form is restricted to the US class-share / rights suffixes, because
# "VOD.L" (London) and "BRK.B" (NYSE class B) are indistinguishable otherwise -
# a first version accepted any ".X" and happily queried EDGAR for Vodafone.
US_SYMBOL_RE = re.compile(r"^[A-Z]{1,5}$|^[A-Z]{1,5}\.(?:A|B|C|U|WS|RT|PR)$")


def stage_item(conn, item):
    """
    Land a fetched item in the STAGING area (not in `news` yet).

    Everything a run finds goes here first; only the canonical item of each
    event is promoted into `news` after the AI has grouped them (see
    promote_run). Written immediately so a crash mid-run loses nothing.
    """
    if NO_WRITE:
        return
    if is_junk_url(item.get("url", "")):
        return
    now = datetime.now(EASTERN).strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.execute(
        "INSERT INTO staging (run_id, ticker, source, lang, item_hash, title_raw,"
        " snippet, url, published_at, first_seen) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (item.get("_run_id") or "", item["ticker"], item["source"],
         item.get("lang", "en"), _hash_of(item), item.get("title", ""),
         item.get("snippet", ""), item.get("url", ""),
         item.get("published_at", ""), now),
    )
    conn.commit()
    item["_staging_id"] = cur.lastrowid


def _event_groups(items, drop_known=True):
    """
    Group the run's items into EVENTS using the AI's own same-event judgement.

    The model already answers `duplicate_of` (the number of the earlier item in
    THIS batch that describes the same event) and `known_event` (same as an
    already-delivered story). Nothing used that for storage - which is why one
    announcement from eight outlets became eight rows.

    `drop_known=False` keeps `known_event` items as their own events instead of
    discarding them: in the live pipeline "known" means "already delivered to
    you" (so it is redundant), but in a read-only research scan it means
    "recycled/older story" - history the user asked to see, just flagged.

    Returns (canonical_items, dropped_items). A dropped item is either a copy of
    a canonical item in this batch, an AI-rejected irrelevant item, or a recycled
    story already delivered.
    """
    # ai_analyze numbers each ticker's batch 1..N independently, so the lookup
    # MUST be keyed by (ticker, _number); a bare _number collided across tickers
    # and attached QFIN copies onto LU/LX rows.
    by_num = {}
    per_ticker_idx = {}
    for it in items:
        tk = str(it.get("ticker") or "")
        per_ticker_idx[tk] = per_ticker_idx.get(tk, 0) + 1
        if not it.get("_number"):
            it["_number"] = per_ticker_idx[tk]
        by_num[(tk, it["_number"])] = it
    def _is_dropped_root(cand):
        return (cand.get("relevant") is False
                or (cand.get("is_known") and drop_known))

    dropped, copies = [], {}
    promoted_roots = set()
    for it in items:
        if it.get("relevant") is False:
            it["_drop_reason"] = "ai_irrelevant"
            dropped.append(it)
            continue
        if it.get("is_known") and drop_known:
            it["_drop_reason"] = "already_delivered"
            dropped.append(it)
            continue
        if it.get("is_dup"):
            tk = str(it.get("ticker") or "")
            cur = it
            visited = {id(cur)}
            root = None
            while cur.get("is_dup") and id(cur) not in promoted_roots:
                nxt = by_num.get((tk, cur.get("_dup_of")))
                if nxt is None or id(nxt) in visited:
                    root = None
                    break
                visited.add(id(nxt))
                cur = nxt
                if not cur.get("is_dup") or id(cur) in promoted_roots:
                    root = cur
                    break
            if root is not None and root is not it and not _is_dropped_root(root):
                copies.setdefault(id(root), []).append(it)
                it["_drop_reason"] = "same_event"
                dropped.append(it)
                continue
            # duplicate_of points nowhere usable, forms a cycle, or points to a
            # dropped item -> promote this item as its own canonical event.
            it["is_dup"] = False
            promoted_roots.add(id(it))
    canon_ids = {id(it) for it in items
                 if it not in dropped}
    canonical = [it for it in items if id(it) in canon_ids]
    for it in canonical:
        group = copies.get(id(it)) or []
        if group:
            it["_copies"] = group
            it["sources_count"] = len(group) + 1
            seen_outlets = []
            for c in group:
                label = f"{c.get('source', '')}: {c.get('title', '')[:80]}"
                if c.get("url"):
                    label += f" ({c['url']})"
                seen_outlets.append(label)
            it["also_seen"] = seen_outlets[:10]
        else:
            it["sources_count"] = 1
    return canonical, dropped


def promote_run(conn, items, run_id=None, tickers=None, staging_ids=None):
    """
    Promote the canonical item of each event into `news`; drop its copies.

    Call this AFTER the AI has grouped the batch and BEFORE update_news_ai (the
    row has to exist for the update to land).
    Returns (promoted, merged_copies, already_delivered).
    """
    if NO_WRITE or conn is None or (not items and not staging_ids
                                    and not (run_id and tickers)):
        return 0, 0, 0
    canonical, dropped = _event_groups(items) if items else ([], [])
    known = sum(1 for it in dropped
                if it.get("_drop_reason") == "already_delivered")
    copies = sum(1 for it in dropped
                 if it.get("_drop_reason") == "same_event")
    for it in canonical:
        insert_news(conn, it)          # carries sources_count / also_seen
        if it.get("sources_count", 1) > 1:
            try:
                conn.execute(
                    "UPDATE news SET sources_count=?, also_seen=? "
                    "WHERE ticker=? AND source=? AND item_hash=?",
                    (it.get("sources_count") or 1,
                     json.dumps(it.get("also_seen") or [], ensure_ascii=False),
                     it["ticker"], it["source"], _hash_of(it)))
                conn.commit()
            except sqlite3.Error:
                pass
        it["_promoted"] = True
    # Mark ONLY the exact staged rows handled by THIS promotion pass.
    # Prefer explicit staging row IDs over (run_id, ticker) so sub-pipelines
    # sharing a ticker (e.g., sector_watch vs stock news, or MACRO vs GLOBAL)
    # never prematurely mark un-analyzed rows as promoted=1.
    try:
        sup_ids = {int(sid) for it in (items or [])
                   for sid in (it.get("_superseded_staging_ids") or []) if sid}
        ids = sorted({int(sid) for sid in (staging_ids or []) if sid}
                     | {int(it.get("_staging_id")) for it in (items or [])
                        if it.get("_staging_id")}
                     | sup_ids)
        handled_tickers = sorted({str(t) for t in (tickers or []) if t}
                                 | {str(it.get("ticker") or "")
                                    for it in (items or []) if it.get("ticker")})
        if ids:
            for i in range(0, len(ids), 200):
                chunk = ids[i:i + 200]
                conn.execute("UPDATE staging SET promoted=1 WHERE id IN (%s)"
                             % ",".join("?" * len(chunk)), chunk)
        elif run_id and handled_tickers:
            placeholders = ",".join("?" * len(handled_tickers))
            conn.execute(
                f"UPDATE staging SET promoted=1 WHERE run_id=? "
                f"AND ticker IN ({placeholders})",
                (run_id, *handled_tickers))
        elif run_id:
            conn.execute("UPDATE staging SET promoted=1 WHERE run_id=?", (run_id,))
        conn.commit()
    except sqlite3.Error:
        pass
    return len(canonical), copies, known


def promote_stale_staging(conn, keep_hours=48, current_run_id=None):
    """
    Recover a run that died between staging and promotion.

    Its items are already marked `seen`, so without this they would be dropped
    silently. They are promoted UNSCORED (importance stays NULL) and
    rescue_orphans scores them on the next run.

    `current_run_id` makes the recovery IMMEDIATE: promote_run marks every row of
    its own run as handled when it finishes, so an un-promoted row carrying a
    DIFFERENT run id can only mean that run never finished. Waiting `keep_hours`
    for those (the old behaviour) meant a crashed run's news sat invisible for up
    to two runs - and since runs are 8-14h apart, 48h was uncomfortably close to
    prune_staging's 3-day deletion, i.e. a genuine risk of losing it.
    """
    if NO_WRITE or conn is None:
        return 0
    cutoff = (datetime.now(EASTERN) - timedelta(hours=keep_hours)) \
        .strftime("%Y-%m-%d %H:%M:%S")
    sql = ("SELECT id, ticker, source, lang, item_hash, title_raw, snippet, url,"
           " published_at FROM staging WHERE promoted=0 AND (first_seen < ?")
    params = [cutoff]
    if current_run_id:
        sql += " OR (run_id != ? AND run_id != '')"
        params.append(str(current_run_id))
    sql += ")"
    try:
        rows = conn.execute(sql, tuple(params)).fetchall()
    except sqlite3.Error:
        return 0
    promoted = 0
    for rid, ticker, source, lang, ih, title, snippet, url, pub in rows:
        try:
            conn.execute(
                "INSERT OR IGNORE INTO news (ticker, source, lang, item_hash,"
                " title_raw, snippet, url, published_at, first_seen) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (ticker, source, lang, ih, title, snippet, url, pub,
                 datetime.now(EASTERN).strftime("%Y-%m-%d %H:%M:%S")))
            conn.execute("UPDATE staging SET promoted=1 WHERE id=?", (rid,))
            promoted += 1
        except sqlite3.Error:
            continue
    if promoted:
        conn.commit()
        print(f"  [staging] recovered {promoted} item(s) from an interrupted run.")
    return promoted


def prune_staging(conn, days=3, promoted_hours=24):
    """
    Rolling clean-up for the temporary landing area.

    Un-promoted rows are kept for `days` (crash recovery looks for them), while
    rows that were already handled are dropped after `promoted_hours` so the
    staging table stays small.
    """
    if NO_WRITE or conn is None:
        return 0
    now = datetime.now(EASTERN)
    old = (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    handled = (now - timedelta(hours=promoted_hours)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        cur = conn.execute(
            "DELETE FROM staging WHERE first_seen < ? "
            "OR (promoted=1 AND first_seen < ?)", (old, handled))
        conn.commit()
        return cur.rowcount
    except sqlite3.Error:
        return 0


def insert_news(conn, item):
    """Store a brand-new item in the news database (raw form, pre-AI)."""
    if NO_WRITE:
        return
    # Safety net for every source. The fetch-level filter covers EXA and
    # Tavily, but Google News / RSS / the 7x24 wires could in principle link a
    # content farm too, and this is the single point all of them funnel
    # through - so a farm that slips past a fetcher still never reaches the DB.
    if is_junk_url(item.get("url", "")):
        return
    now = datetime.now(EASTERN).strftime("%Y-%m-%d %H:%M:%S")
    h = _hash_of(item)
    # NOTE: this column set stays the ORIGINAL one on purpose. `sources_count` is
    # written by promote_run's guarded UPDATE instead, so the insert also works
    # against a hand-built or legacy `news` schema without the newer columns
    # (several audit fixtures create their own table).
    conn.execute(
        "INSERT OR IGNORE INTO news (ticker, source, lang, item_hash, title_raw, "
        "url, snippet, published_at, first_seen) VALUES (?,?,?,?,?,?,?,?,?)",
        (item["ticker"], item["source"], item.get("lang", "en"), h,
         item.get("title", ""), item.get("url", ""), item.get("snippet", ""),
         item.get("published_at", ""), now),
    )
    conn.commit()


def update_news_ai(conn, item):
    """Write the AI-enriched fields (translation, summary, score, ...) back."""
    if NO_WRITE:
        return
    h = _hash_of(item)
    # When AI was unavailable, leave `importance` as NULL so rescue_orphans()
    # re-queues the row on the next run instead of letting prune_db() drop it
    # as low-score junk.
    imp = None if item.get("_ai_unavailable") else item.get("importance")
    conn.execute(
        "UPDATE news SET title_en=?, summary=?, category=?, importance=?, "
        "sentiment=?, reason=?, impact=? WHERE ticker=? AND source=? AND item_hash=?",
        (item.get("title_en", ""), item.get("summary", ""),
         item.get("category", "other"), imp,
         item.get("sentiment", "neutral"), item.get("reason", ""),
         item.get("impact", ""),
         item["ticker"], item["source"], h),
    )
    conn.commit()


def mark_pushed(conn, item, pushed, delivery_failed=False):
    """Set the pushed flag (1 = went to the Telegram digest) and retry flag."""
    if NO_WRITE:
        return
    h = _hash_of(item)
    df = 1 if (delivery_failed and not pushed) else 0
    try:
        conn.execute(
            "UPDATE news SET pushed=?, delivery_failed=? "
            "WHERE ticker=? AND source=? AND item_hash=?",
            (1 if pushed else 0, df, item["ticker"], item["source"], h),
        )
    except sqlite3.OperationalError:
        conn.execute(
            "UPDATE news SET pushed=? WHERE ticker=? AND source=? AND item_hash=?",
            (1 if pushed else 0, item["ticker"], item["source"], h),
        )
    conn.commit()


def persist_push_state(conn, pending, delivered, now=None, failed_sections=None):
    """
    Write delivery state ONLY for the sections Telegram actually accepted.

    'pending' maps a section name -> (all_items, pushed_subset). Each group's
    rows are written (1 for the subset, 0 for the rest) but only when that
    section was really delivered; a failed section marks its selected subset
    with delivery_failed=1 so the next run retries delivery without re-scoring,
    and only delivered items enter the repeat/event ledger.
    Returns the number of items that were really sent.
    """
    sent = 0
    failed = set(failed_sections or ())
    for name, pair in (pending or {}).items():
        group, subset = pair if pair else ([], [])
        ok = name in (delivered or set())
        is_failed = (not ok) and (name in failed)
        chosen = {id(it) for it in (subset or [])}
        seen_ids = set()
        for it in list(group or []) + list(subset or []):
            if id(it) in seen_ids:
                continue
            seen_ids.add(id(it))
            in_subset = id(it) in chosen
            mark_pushed(conn, it, bool(ok and in_subset),
                        delivery_failed=bool(is_failed and in_subset))
        if ok and subset:
            record_pushed_stories(conn, subset, now=now)
            sent += len(subset)
    return sent


def rescue_failed_deliveries(conn, config):
    """Re-queue previously AI-scored rows whose Telegram delivery failed.

    Preserves their existing AI score/summary so retries cost zero LLM tokens.
    """
    if conn is None:
        return []
    configured = [str(t).strip().upper() for t in (config.get("tickers") or [])
                  if str(t).strip()]
    allowed = sorted(set(configured) | set(PSEUDO_TICKERS))
    if not allowed:
        return []
    cutoff = (datetime.now(EASTERN)
              - timedelta(days=NEWS_RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        marks = ",".join("?" * len(allowed))
        rows = conn.execute(
            "SELECT ticker, source, item_hash, title_raw, title_en, summary, "
            "snippet, category, importance, sentiment, reason, impact, url, "
            "published_at, first_seen, lang, COALESCE(sources_count, 1) "
            "FROM news WHERE delivery_failed=1 AND pushed=0 "
            "AND importance IS NOT NULL AND first_seen >= ? "
            "AND UPPER(ticker) IN (" + marks + ") "
            "ORDER BY first_seen DESC LIMIT 40",
            tuple([cutoff] + allowed),
        ).fetchall()
    except sqlite3.Error:
        return []
    items = []
    for (tk, src, h, tr, te, summ, snip, cat, imp, sent, rsn, impct, url,
         pub, fseen, lang, scnt) in rows:
        items.append({
            "source": src,
            "ticker": tk,
            "id": h,
            "_hash": h,
            "title": tr or "",
            "title_en": te or tr or "",
            "summary": summ or "",
            "snippet": snip or "",
            "category": cat or "other",
            "importance": imp,
            "sentiment": sent or "neutral",
            "reason": rsn or "",
            "impact": impct or "",
            "url": url or "",
            "date": pub or "",
            "published_at": pub or "",
            "first_seen": fseen or "",
            "lang": lang or "en",
            "sources_count": scnt or 1,
            "push": True,
            "relevant": True,
            "rescued": True,
            "_delivery_retry": True,
            "_story_tokens": story_tokens(tr or te or ""),
        })
    return items


def list_news(conn, ticker=None, limit=300):
    """Return stored news (last ~3 weeks) as a list of dicts for browsing.

    Includes `item_hash` so the panel can delete an individual row (the hash is
    what identifies a row together with its ticker and source).
    """
    cols = ["ticker", "source", "lang", "title_en", "title_raw", "summary",
            "category", "importance", "sentiment", "pushed", "url",
            "published_at", "first_seen", "reason", "impact", "item_hash",
            "sources_count", "also_seen"]
    if ticker:
        rows = conn.execute(
            "SELECT ticker, source, lang, title_en, title_raw, summary, category, "
            "importance, sentiment, pushed, url, published_at, first_seen, reason, "
            "impact, item_hash, sources_count, also_seen FROM news WHERE ticker=? "
            "ORDER BY first_seen DESC, id DESC LIMIT ?",
            (ticker, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT ticker, source, lang, title_en, title_raw, summary, category, "
            "importance, sentiment, pushed, url, published_at, first_seen, reason, "
            "impact, item_hash, sources_count, also_seen FROM news "
            "ORDER BY first_seen DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(zip(cols, r)) for r in rows]


def delete_news_item(conn, ticker, source="", item_hash="", title="", url="",
                     keep_ledger=False):
    """
    Delete ONE stored news row, plus (by default) the repeat-gate memory it
    created.

    Removing the ledger entry matters: if the row was pushed, leaving it in
    `pushed_stories` would keep suppressing that story. Deleting the user's
    copy is an explicit "I don't want this", so it also clears the memory that
    would block the same story from being pushed again. Pass keep_ledger=True
    to remove the row from the browser view while keeping the dedup memory.

    Identified by (ticker, source, item_hash) when available (what the panel
    sends), else by an exact title/URL match so a hand-typed call still works.
    Returns a dict describing what was removed.
    """
    result = {"deleted": 0, "ledger_removed": 0}
    where, params = "", []
    if item_hash:
        where = "ticker=? AND source=? AND item_hash=?"
        params = [ticker, source, item_hash]
    elif url:
        where, params = "ticker=? AND url=?", [ticker, url]
    elif title:
        where, params = "ticker=? AND (title_raw=? OR title_en=?)", [ticker, title, title]
    else:
        return result
    rows = conn.execute(f"SELECT url, title_raw, title_en FROM news WHERE {where}",
                        params).fetchall()
    cur = conn.execute(f"DELETE FROM news WHERE {where}", params)
    result["deleted"] = cur.rowcount
    if not keep_ledger:
        # Clear the repeat-gate / EVENT-gate memory for the deleted stories.
        #
        # Clearing only the per-story key is not enough: the event guard matches
        # on `event_key` ("earnings:2026Q2"), so deleting one article about an
        # earnings release left the event suppressed and every other article
        # about it stayed blocked - the user deletes the item and the story
        # simply never comes back. Deleting the row is an explicit "I don't want
        # this", so the event memory for that exact event goes with it, letting
        # a genuine re-report reach them again.
        #
        # One key per identity the row could have been recorded under (URL,
        # normalised headline, event), plus an event-key fallback on the stored
        # title so seeded/legacy rows are covered too.
        try:
            for (u, tr, te) in rows:
                keys = set()
                if u:
                    keys.update(_story_keys({"ticker": ticker, "url": u, "title": tr or te or ""}))
                    keys.add(story_key({"ticker": ticker, "url": u, "title": ""}))
                if tr:
                    keys.add(story_key({"ticker": ticker, "url": "", "title": tr}))
                if te:
                    keys.add(story_key({"ticker": ticker, "url": "", "title": te}))
                for sk in keys:
                    c2 = conn.execute(
                        "DELETE FROM pushed_stories WHERE ticker=? AND story_key=?",
                        (ticker, sk))
                    result["ledger_removed"] += c2.rowcount
                # Opaque Google News rows store a 'd:<origin|title>' key in
                # pushed_stories, while `news` does not retain `origin`. Match
                # on the recorded title as well so deleting them clears the ledger.
                titles_to_clear = {t[:300] for t in (tr, te) if t}
                for tmatch in titles_to_clear:
                    c2b = conn.execute(
                        "DELETE FROM pushed_stories WHERE ticker=? AND title=?",
                        (ticker, tmatch))
                    result["ledger_removed"] += c2b.rowcount
                # Event-level memory (any row for this event, however stored).
                ev = event_key({"title": tr or te or "", "title_en": te or ""})
                if ev:
                    c3 = conn.execute(
                        "DELETE FROM pushed_stories WHERE ticker=? AND event_key=?",
                        (ticker, ev))
                    result["ledger_removed"] += c3.rowcount
                    result["event_cleared"] = ev
        except Exception as exc:
            print(f"  [warn] could not clear push ledger: {exc}", file=sys.stderr)
    conn.commit()
    return result


def acquire_run_lock():
    """
    Take an exclusive lock so two updater processes cannot run at once.

    cron fires twice a day, but the panel's "Run now" can start a second run
    while the first is still going. Both would write news.db (WAL + a 30s busy
    timeout mostly hides it) and, worse, BOTH could send a Telegram digest -
    a duplicate message with no way to tell which run produced it.

    Returns (state, handle):
      ('acquired', file)  - this process owns the run; keep the handle open
      ('busy', None)      - another run holds it; the caller should exit quietly
      ('unavailable', None) - no locking here (e.g. no fcntl, or --no-write);
                            carry on, the old behaviour
    """
    if NO_WRITE:
        return "unavailable", None
    try:
        import errno
        import fcntl  # POSIX only; the updater runs on the Linux VM
    except Exception:
        return "unavailable", None
    try:
        # Open without truncating ("a+") so a contended second process never
        # wipes the active holder's PID before flock fails.
        fh = open(os.path.join(BASE_DIR, RUN_LOCK_FILE), "a+")
    except Exception:
        return "unavailable", None
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        fh.close()
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            return "busy", None
        return "unavailable", None
    except Exception:
        fh.close()
        return "unavailable", None
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
    except Exception:
        pass
    return "acquired", fh


# ---------------------------------------------------------------------------
# Rolling cleanup: always ~3 weeks of news, dedup hashes a bit longer
# ---------------------------------------------------------------------------
# Rows stored under these pseudo-tickers belong to the macro/global tiers, not to
# a holding, so they survive any watchlist change.
PSEUDO_TICKERS = ("MACRO", "GLOBAL")


def ticker_is_current(ticker, configured):
    """
    True when a stored row belongs to the current watchlist.

    Sector rows are stored as '<TICKER>~SECTOR', so they follow their base
    ticker: remove LX and its sector rows go with it. The macro/global tiers use
    pseudo-tickers and are never a holding, so they always stay.
    """
    t = str(ticker or "").strip().upper()
    if not t:
        return False
    if t in PSEUDO_TICKERS:
        return True
    base = t.split("~", 1)[0]
    for x in (configured or []):
        if str(x).strip().upper() == base:
            return True
    return False


def prune_unconfigured_tickers(conn, configured, dry_run=False):
    """
    Delete stored rows that belong to a ticker no longer in the watchlist.

    Swapping a holding out of `tickers` used to leave its news in news.db for the
    whole 21-day retention, and the hosted page mirrors the database - so a
    removed stock (HUIZ was the live case) kept appearing on the web page long
    after it left the portfolio.

    Removes it from every table a removal owns: the archive (`news`), the staging
    rows, the `seen` hashes (otherwise they would keep suppressing the same story
    if the ticker is ever added back) and the `last_fetched` / `pushed_stories`
    bookkeeping. An empty watchlist means "no information", NOT "delete
    everything" - a broken config must never wipe the archive.

    Returns {ticker: rows_removed}. dry_run only counts, so it works on a
    read-only connection too.
    """
    wanted = [t for t in (configured or []) if str(t).strip()]
    if not wanted:
        return {}
    removed = {}
    for table in ("news", "staging", "seen", "last_fetched", "pushed_stories"):
        try:
            tickers = [r[0] for r in conn.execute(
                f"SELECT DISTINCT ticker FROM {table}")]
        except sqlite3.Error:
            continue
        stale = [t for t in tickers if not ticker_is_current(t, wanted)]
        if not stale:
            continue
        for t in stale:
            n = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE ticker=?",
                             (t,)).fetchone()[0]
            removed[t] = removed.get(t, 0) + n
        if not dry_run:
            marks = ",".join("?" * len(stale))
            conn.execute(f"DELETE FROM {table} WHERE ticker IN ({marks})", stale)
    if not dry_run:
        conn.commit()
    return removed


def prune_db(conn, config=None):
    """
    Rolling cleanup, run on every run:
      - DELETE news rows older than NEWS_RETENTION_DAYS (default 21) so the DB
        always holds about three weeks of news + useful data.
      - DELETE seen hashes older than SEEN_RETENTION_DAYS (default 21, same as
        news) so a recycled re-publication is treated as fresh again after the
        window (the `seen` ledger also powers the semantic-dedup history).
      - DELETE pushed_stories entries older than max(news_retention_days,
        event_repeat_window_days * 3).
      - VACUUM when the file exceeds DB_SIZE_LIMIT_BYTES (deletes alone don't
        physically shrink a SQLite file).
    Returns (rows_deleted, vacuumed) for logging.
    """
    rows_deleted = 0
    vacuumed = False
    if NO_WRITE:
        return rows_deleted, vacuumed
    try:
        cfg = config or {}
        news_days = max(1, _cfg_int(cfg, "news_retention_days", NEWS_RETENTION_DAYS))
        seen_days = max(news_days, _cfg_int(cfg, "seen_retention_days", SEEN_RETENTION_DAYS))
        ev_days = max(1, _cfg_int(cfg, "event_repeat_window_days", EVENT_REPEAT_WINDOW_DAYS))
        pushed_days = max(news_days, ev_days * 3)
        cutoff_news = (datetime.now(EASTERN) - timedelta(days=news_days)) \
            .strftime("%Y-%m-%d %H:%M:%S")
        cutoff_seen = (datetime.now(EASTERN) - timedelta(days=seen_days)) \
            .strftime("%Y-%m-%d %H:%M:%S")
        cutoff_pushed = (datetime.now(EASTERN) - timedelta(days=pushed_days)) \
            .strftime("%Y-%m-%d %H:%M:%S")
        cur = conn.execute("DELETE FROM news WHERE first_seen < ?", (cutoff_news,))
        rows_deleted += cur.rowcount
        cur = conn.execute("DELETE FROM seen WHERE first_seen < ?", (cutoff_seen,))
        rows_deleted += cur.rowcount
        cur = conn.execute("DELETE FROM pushed_stories WHERE pushed_at < ?",
                           (cutoff_pushed,))
        rows_deleted += cur.rowcount
        # Content-aware junk purge: a low-scored row that was never pushed has no
        # value in a browsable archive - it is exactly the "why is this in my
        # database?" class. Age-based pruning alone kept it for the full 21 days.
        # Rows younger than the grace window are kept so the panel still shows
        # what just arrived.
        if JUNK_IMPORTANCE_MAX > 0:
            junk_cutoff = (datetime.now(EASTERN)
                           - timedelta(hours=JUNK_GRACE_HOURS)) \
                .strftime("%Y-%m-%d %H:%M:%S")
            cur = conn.execute(
                "DELETE FROM news WHERE pushed=0 AND importance IS NOT NULL "
                "AND importance <= ? AND first_seen < ?",
                (JUNK_IMPORTANCE_MAX, junk_cutoff))
            if cur.rowcount:
                print(f"  [prune] removed {cur.rowcount} low-value stored row(s) "
                      f"(never pushed, importance <= {JUNK_IMPORTANCE_MAX}).")
            rows_deleted += cur.rowcount
        conn.commit()

        if os.path.exists(DB_FILE) and os.path.getsize(DB_FILE) > DB_SIZE_LIMIT_BYTES:
            conn.execute("VACUUM")
            vacuumed = True
    except Exception as exc:
        print(f"  [warn] DB prune failed: {exc}", file=sys.stderr)
    return rows_deleted, vacuumed


# ---------------------------------------------------------------------------
# Orphan rescue: recover items a crashed run stored but never pushed
# ---------------------------------------------------------------------------
def rescue_orphans(conn, config):
    """
    Recovery pass for the mark-seen-before-push gap: items are marked seen and
    stored in `news` during the fetch loop, but only AI-analyzed and pushed
    LATER in the run. A run that dies in between (crash, OOM on the small VM,
    AI outage at the wrong moment) leaves rows with importance IS NULL that
    are ALREADY in the seen ledger - no later run picks them up (is_new()
    says no) and they silently never reach a digest. Items that a busy run
    deferred at the trim step land in the same state.

    This runs BEFORE the fetch loop, so everything it finds was stored by a
    PREVIOUS run. Re-queued items go through the normal pipeline: AI analysis,
    importance floor, AI veto, per-ticker caps - nothing is pushed blindly.
    Rows the previous run deliberately stored-only (importance set, pushed=0)
    are NOT touched.

    Two hard-won details:
      - the batch is bounded generously (ORPHAN_RESCUE_LIMIT, not
        max_items_per_run) so a backlog always drains instead of starving
        behind the newest items;
      - every attempt increments `rescues` and rows that keep failing are left
        alone after ORPHAN_MAX_RESCUES, so a permanently unanalyzable row can
        never loop forever.
    """
    if NO_WRITE or conn is None:
        return []
    # Only tickers still in the config: after a watchlist swap the archive
    # still holds unanalyzed rows for the REMOVED names, and re-queueing them
    # would spend AI tokens on, and potentially push, news for a company the
    # user no longer follows.
    configured = [str(t).strip().upper()
                  for t in (config.get("tickers") or []) if str(t).strip()]
    allowed = list(dict.fromkeys(configured + list(PSEUDO_TICKERS)))
    if not allowed:
        return []
    cutoff = (datetime.now(EASTERN)
              - timedelta(days=NEWS_RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    limit = ORPHAN_RESCUE_LIMIT
    try:
        marks = ",".join("?" * len(allowed))
        rows = conn.execute(
            "SELECT ticker, source, item_hash, title_raw, url, snippet, lang, "
            "published_at, first_seen FROM news "
            "WHERE importance IS NULL AND pushed=0 AND first_seen >= ? "
            "AND COALESCE(rescues, 0) < ? "
            "AND UPPER(ticker) IN (" + marks + ") "
            "ORDER BY first_seen DESC LIMIT ?",
            tuple([cutoff, ORPHAN_MAX_RESCUES] + allowed + [limit]),
        ).fetchall()
    except Exception as exc:
        print(f"  [warn] orphan-rescue query failed: {exc}", file=sys.stderr)
        return []
    items = []
    for (ticker, source, h, title, url, snippet, lang, published_at,
         first_seen) in rows:
        items.append({
            "source": source,
            "ticker": ticker,
            # The original raw item id is gone (only its hash is stored), so
            # '_hash' carries the DB hash - update_news_ai / mark_pushed use
            # it to hit the right row. 'id' is just a placeholder.
            "id": h,
            "_hash": h,
            "title": title or "",
            "url": url or "",
            "date": published_at or "",
            "published_at": published_at or "",
            "first_seen": first_seen,
            "lang": lang or "en",
            "snippet": snippet or "",
            "rescued": True,
        })
    if items and not NO_WRITE:
        # Count the attempt now: if this run dies again before analysis, the
        # next run still sees progress instead of retrying the same row forever.
        try:
            for it in items:
                conn.execute("UPDATE news SET rescues = COALESCE(rescues, 0) + 1 "
                             "WHERE ticker=? AND source=? AND item_hash=?",
                             (it["ticker"], it["source"], it["_hash"]))
            conn.commit()
        except Exception as exc:
            print(f"  [warn] orphan-rescue bookkeeping failed: {exc}", file=sys.stderr)
    return items


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------
def is_chinese(text):
    return bool(text and CJK_RE.search(text))


# A 2-character CJK company name is only a REAL mention when it sits at a
# boundary. Otherwise it is a coincidental substring of an unrelated word:
#   "1.47亿元保偏光纤"   -> 元保 = 元(from 亿元) + 保(from 保偏)  -> junk
#   "80美元保护套"        -> 元保 = 元(from 美元) + 保(from 保护套) -> junk
#   "智元保持断层式领先"  -> 元保 = 元 + 保(from 保持)            -> junk
# A mention counts when the character BEFORE is not CJK (start / punctuation /
# space), or is a common connector (与元保合作), or the character AFTER is not
# CJK, or is a legitimate name continuation (元保科技 / 元保保险 / 元保集团).
# A DIGIT before it is always part of a number phrase ("600元保险" = 600-yuan
# insurance), so that never counts.
NAME_PREFIXES = set("与和及由为被向从在据是对给跟同了将已拟欲再又称说报"
                    "，。、；：）」】)(")
# A company name that is also the prefix of an UNRELATED organisation. Only
# clearly-measured collisions belong here: the general rule below accepts a match
# on EITHER side, and tightening it to "both sides must be clear" was measured
# to reject 18 of 112 real headlines (陆控第三季营收, 元保披露高管减持,
# 元保联合清华), so this list stays narrow and evidence-based.
#   乐信圣文  - a mobile-game studio that is not LexinFintech (stored as LX news
#               on every run until 2026-11-01).
NAME_PREFIX_COLLISIONS = {
    "乐信": ("圣文",),
}
# Only the FIRST character of each legitimate continuation word belongs here:
# 保(保险) 科(科技) 集(集团) 控(控股) 信(信息) 服(服务) 网(网络) 数(数据)
# 金(金服/金融) 有(有限) 公(公司) 银(银行) 经(经纪) 平(平台) 商(商城) 贷
# 支(支付) 理(理财) 国(国际) 香(香港) 中(中国) 证(证券) 投(投资) 资(资产)
# 管(管理) 融(金融). Including later characters (息, 务, 络...) would accept a
# coincidental match: "音乐信息" would look like 乐信 + 息.
NAME_CONTINUATIONS = set("保科集控信服网数金有公银经平商贷支理国香中证投资管融")
# News words that legitimately FOLLOW a company name in a headline
# ("美股乐信财报超预期" = 乐信 + 财报, "元保股价上涨" = 元保 + 股价). Without these
# the boundary rule dropped real coverage, because both neighbours are CJK.
NEWS_CONTINUATIONS = set("财股业发涨跌被获宣公将价报季盈净")
# Currency / measure characters that turn a leading 元 into a money phrase
# ("美<元保>证金" = USD deposit, "亿<元保>偏光纤" = billion-yuan PM fiber).
UNIT_PREFIXES = set("美欧港日加澳亿万")


def _term_in_text(term, text):
    """
    Does 'term' appear in 'text' as a REAL mention (not a coincidental
    substring)? Long (>=3 char) CJK terms use substring matching; Latin/English
    terms match case-insensitively with alphanumeric word boundaries (so 'Qfin'
    matches 'QFIN Holdings...' without matching inside unrelated words);
    2-character CJK terms use the boundary rule above.
    """
    if not term or not text:
        return False
    term = str(term)
    text = str(text)
    if not is_chinese(term):
        low_t = term.lower()
        low_h = text.lower()
        if re.fullmatch(r"[a-z0-9 .\-&]+", low_t):
            return bool(re.search(
                r"(?<![a-z0-9])" + re.escape(low_t) + r"(?![a-z0-9])", low_h))
        return low_t in low_h
    n = len(term)
    if n >= 3:
        return term in text
    idx = text.find(term)
    while idx >= 0:
        before = text[idx - 1] if idx > 0 else ""
        after = text[idx + n:idx + n + 1]
        # Part of a number/money phrase, not a company name.
        if before.isdigit() or (term[:1] in "元角分" and before in UNIT_PREFIXES):
            idx = text.find(term, idx + 1)
            continue
        # A name that is also the prefix of an UNRELATED organisation. Only the
        # clearly-measured cases go here: the general boundary rule below must
        # stay permissive (accepting on either side), because tightening it to
        # "both sides must be clear" rejected real coverage - 陆控第三季营收,
        # 元保披露高管减持, 元保联合清华 - 18 of 112 real headlines in the
        # 2026-11-01 benchmark, including 9/10-rated ones.
        if text.startswith(NAME_PREFIX_COLLISIONS.get(term, ()), idx + n):
            idx = text.find(term, idx + 1)
            continue
        if (not before) or (not is_chinese(before)) or (before in NAME_PREFIXES) \
                or (not after) or (not is_chinese(after)) \
                or (after in NAME_CONTINUATIONS) or (after in NEWS_CONTINUATIONS):
            return True
        idx = text.find(term, idx + 1)
    return False


def strip_tags(text):
    return html.unescape(re.sub(r"<[^>]+>", "", text or "")).strip()


# Wire items are formatted "SUBJECT：detail" - "美联储卡什卡利：不清楚利率需要提高
# 到什么水平". The same subject filing three entries in one run is ONE story for
# a reader, so only the first per subject is kept (the caller tracks the set).
WIRE_SUBJECT_RE = re.compile(r"^\s*([^：:，。；！？\s]{2,14})[：:]")


def wire_subject_key(text):
    """Speaker/subject prefix of a wire item ('' when there is none)."""
    m = WIRE_SUBJECT_RE.match(text or "")
    return m.group(1).strip() if m else ""


def _normalize_pub(s, naive_tz=EASTERN):
    """ISO-ish string for the DB, or ''."""
    dt = _parse_pub(s, naive_tz=naive_tz)
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else ""


def _zh_date_to_et(s):
    """
    Normalize a Chinese-source date string (Beijing wall-clock: Eastmoney
    search dates, Eastmoney 7x24 showTime, Sina 7x24 create_time) to an
    Eastern-time 'YYYY-MM-DD HH:MM:SS' string ('' if unparseable). Doing this
    at the fetcher boundary means every downstream consumer - the delta
    filters, published_at storage, digest ordering - sees consistent ET.
    """
    return _normalize_pub(s, naive_tz=BEIJING)


def _is_stale_item(item, max_age_hours=MAX_NEWS_AGE_HOURS):
    """
    True if the item's publish time PARSES and is older than max_age_hours.
    This is the hard freshness backstop: search engines/APIs (EXA neural
    search especially) sometimes ignore their own date filters and serve
    months-old stories as "new"; whatever a source claims, nothing older
    than this window may enter the pipeline. Undated items return False
    here (nothing to check) - the per-source delta filters handle those
    where a usable date exists.
    """
    try:
        hours = float(max_age_hours)
    except Exception:
        hours = float(MAX_NEWS_AGE_HOURS)
    if hours <= 0:
        return False  # backstop disabled via config (max_news_age_hours: 0)
    dt = _parse_pub(item.get("date", "") or item.get("published_at", ""))
    if dt is None:
        return False
    return dt < datetime.now(EASTERN) - timedelta(hours=hours)


def _item_age_hours(item):
    """Age in hours from the item's publish time to now, or None if undated."""
    dt = _parse_pub(item.get("published_at") or item.get("date") or "")
    if dt is None:
        return None
    return (datetime.now(EASTERN) - dt).total_seconds() / 3600.0


# ---------------------------------------------------------------------------
# Stale fiscal period: the evergreen-page trap
# ---------------------------------------------------------------------------
# Some pages carry a FRESH date but describe a period that ended months ago.
# Measured 2026-11-10: "LexinFintech Holdings Ltd. R (1LFA.HA) Q4 FY2025 earnings
# call transcript" was pushed to Telegram on 10 November 2026. The Yahoo page's
# date was 2026-11-09, so every freshness gate passed - but Q4 FY2025 ended on
# 31 December 2025, eleven months earlier. That is exactly the "LX news which are
# very old" item.
#
# The fix reads the period out of the HEADLINE and refuses one that ended too
# long ago. It is deliberately based on the title: the page's date is the thing
# that lied, so it cannot be the thing we trust.
PERIOD_STALE_DAYS = 150
_PERIOD_RES = (
    re.compile(r"\bQ([1-4])\s*(?:FY\s*)?(20\d{2})\b", re.I),          # Q4 FY2025
    re.compile(r"\b(20\d{2})\s*Q([1-4])\b", re.I),                     # 2026 Q3
    re.compile(r"\bFY\s*(20\d{2})\b", re.I),                           # FY2025
    re.compile(r"\b(first|second|third|fourth)\s+quarter\s+(?:of\s+)?(20\d{2})\b", re.I),
    re.compile(r"\b(first|second|third|fourth)\s+quarter\s+(?:of\s+)?(?:fiscal\s+)?(20\d{2})\b", re.I),
    re.compile(r"(20\d{2})\s*年\s*第?\s*([一二三四1-4])\s*季度"),        # 2026年第三季度
    re.compile(r"第\s*([一二三四1-4])\s*季度\s*[（(]?\s*(20\d{2})"),      # 第三季度（2026）
)
_ZH_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "1": 1, "2": 2, "3": 3, "4": 4}
_EN_ORD = {"first": 1, "second": 2, "third": 3, "fourth": 4}


def stale_fiscal_period(text, now=None, max_age_days=None):
    """
    True when a headline names a fiscal period that ended too long ago.

    False when no period is named - most headlines name none, and this must
    never drop an item that does not actually claim a period.
    """
    t = str(text or "")
    if not t:
        return False
    now = now or datetime.now(EASTERN)
    limit = PERIOD_STALE_DAYS if max_age_days is None else float(max_age_days)
    end_dates = []
    for pat in _PERIOD_RES:
        for m in pat.finditer(t):
            quarter = year = None
            for g in m.groups():
                if not g:
                    continue
                word = str(g).lower()
                if word in _EN_ORD:
                    quarter = _EN_ORD[word]
                elif re.fullmatch(r"[1-4一二三四]", str(g)):
                    quarter = _ZH_NUM.get(str(g))
                elif re.fullmatch(r"20\d{2}", str(g)):
                    year = int(g)
            if year is None:
                continue
            if quarter:
                month = quarter * 3
                if month == 12:
                    end = datetime(year, 12, 31, tzinfo=EASTERN)
                else:
                    # Last day of the quarter's final month (Q2 -> 30 June).
                    end = datetime(year, month + 1, 1, tzinfo=EASTERN) - timedelta(days=1)
            else:
                end = datetime(year, 12, 31, tzinfo=EASTERN)
            end_dates.append(end)
    if not end_dates:
        return False
    # Judge comparative headlines ("Q3 2026 vs FY2025") by the NEWEST period named.
    return (now - max(end_dates)).days > limit


# ---------------------------------------------------------------------------
# Relevance + duplicate detection (the "why is this in my digest?" layer)
# ---------------------------------------------------------------------------
# Titles carry a lot of machine noise that must not count as "content" when
# comparing two headlines: Google News appends " - Publisher", most items end
# with the outlet name after a dash/pipe, and HUIZ's own name keeps appearing
# inside story titles.
_TITLE_NOISE_RE = re.compile(
    r"(?i)\b(h1|q[1-4]|fy\s?\d{2}|20\d{2})\b|谷歌新闻|新浪财经|网易订阅|"
    r"东方财富|腾讯新闻|搜狐|百度|今日头条|\s+[-–—]\s+[^-–—]{2,28}$|\s+\|\s+[^|]{2,28}$")
_STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "with",
    "at", "by", "as", "is", "are", "its", "it", "after", "before", "from",
    "news", "stock", "stocks", "shares", "says", "said", "new", "will",
    "co", "ltd", "inc", "corp", "company", "companies", "q2", "q1", "q3",
    "q4", "results", "report", "reports", "announces", "announced",
}


def _clean_title(title):
    """Lowercased title with publisher/noise suffixes stripped."""
    t = strip_tags(str(title or "")).lower()
    t = re.sub(r"\s+", " ", t)
    t = _TITLE_NOISE_RE.sub(" ", t)
    return t.strip(" -|·—–:：,，。.")


_SHORT_STORY_TOKENS = frozenset({"up", "sp", "s&p"})


def story_tokens(title):
    """
    Comparable token set for a headline: latin words + CJK bigrams.

    CJK is split into overlapping bigrams because there is no word
    segmentation here - it makes 保险行业景气度 and 保险行业景气 comparable while
    keeping unrelated sentences apart. Returns a set (empty when the title is
    too short to compare safely).
    """
    t = _clean_title(title)
    if not t:
        return set()
    tokens = set()
    for w in re.findall(r"s&p|[a-z0-9][a-z0-9.%]*", t):
        if (len(w) >= 3 or w in _SHORT_STORY_TOKENS) and w not in _STOPWORDS:
            tokens.add(w)
    for run in re.findall(r"[\u4e00-\u9fff]+", t):
        if len(run) == 1:
            continue
        for i in range(len(run) - 1):
            tokens.add(run[i:i + 2])
    return tokens


def strip_outlet_tail(title):
    """
    Drop a trailing ' - Publisher' suffix ("... - Moomoo", "... - 文学城").

    This matters for RELEVANCE, not just for dedup: Google News appends the
    publisher to every title, and the publisher can itself be a portfolio brand.
    Measured 2026-11-01: a 住友电工 earnings item was stored as TIGR news purely
    because it was published by Moomoo (TIGR's own app), and a Tiger Safari
    travel piece matched "Tiger Brokers". The suffix is not part of the story.
    """
    t = str(title or "").strip()
    parts = re.split(r"\s+[-–—|]\s+", t)
    if len(parts) > 1:
        tail = parts[-1]
        if len(tail) <= 20 and not re.search(r"\d", tail):
            return " - ".join(parts[:-1])
    return t


def normalize_title(title):
    """
    Comparable form of a headline: drop a trailing ' - publisher' suffix, then
    all punctuation and whitespace, lowercased. The SAME story syndicated to two
    outlets ("… - 新浪财经" / "… - East Money") collapses to one key, which the
    per-source seen hash (source + url + title) cannot do because the URL and
    often the title differ slightly.

    The publisher tail is only removed when it really looks like an outlet name:
    SHORT and free of digits. Chinese portals and company pages also use the form
    "<company> - <the actual story>" ("奇富科技 - 宣布3亿美元回购计划"); cutting at
    the first separator reduced every such headline to the company name alone, so
    a buyback looked like a duplicate of the earnings release and was dropped
    before it was even stored.
    """
    t = strip_outlet_tail(title)
    return re.sub(r"[\s\W_]+", "", t, flags=re.UNICODE).lower()[:80]


# How far back the same-title guard looks. A story re-published under a new URL
# within this window is not stored again (the digest gates are separate).
SAME_TITLE_WINDOW_HOURS = 72


def recent_stored_titles(conn, ticker, hours=SAME_TITLE_WINDOW_HOURS):
    """Normalized titles (raw AND translated) already stored for this ticker."""
    if conn is None:
        return set()
    cutoff = (datetime.now(EASTERN) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        rows = conn.execute(
            "SELECT title_raw, title_en FROM news WHERE ticker=? AND first_seen >= ?",
            (ticker, cutoff)).fetchall()
    except sqlite3.Error:
        return set()
    out = set()
    for raw, en in rows:
        for value in (raw, en):
            key = normalize_title(value)
            if key:
                out.add(key)
    return out


def _jaccard(a, b):
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / float(len(a | b))


def _containment(a, b):
    """How much of the SMALLER token set appears in the larger one."""
    if not a or not b:
        return 0.0
    return len(a & b) / float(min(len(a), len(b)))


def _same_story(a, b):
    """
    Are two token sets the same story (a re-report, a syndicated copy, a
    different outlet's headline for one event)? Containment catches the
    "same headline, one with extra words" case that Jaccard alone misses.

    TINY sets must be IDENTICAL. The previous rule used containment >= 0.999
    whenever either side had fewer than three tokens, and containment divides by
    the SMALLER set - so a one-token headline matched anything containing that
    token. After _TITLE_NOISE_RE and the stopword list strip "results"/"report"/
    "announces"/years, real headlines shrink to a single token, and a replay of
    167 stored LX headlines collapsed 40 of them, including a Citi downgrade, an
    insider RSU exercise and a 6-K - none of which is a duplicate of the others.
    """
    if not a or not b:
        return False
    if min(len(a), len(b)) < 3:
        return a == b
    if _containment(a, b) >= STORY_CONTAINMENT_MIN:
        return True
    return _jaccard(a, b) >= STORY_JACCARD_MIN


# Which source wins when several outlets carry the same story. The order
# encodes SIGNAL, not volume: a Chinese-language report, a filing or the
# company's own site beats a syndication aggregator.
STORY_SOURCE_RANK = {
    "SEC": 0, "HKEX": 0, "RSS": 1, "GoogleNewsSite": 2, "DeepSeekHK": 2,
    "DeepSeekCorp": 2, "GoogleNewsZH": 3, "Guba": 3, "Eastmoney": 4,
    "DeepSeekPress": 4, "DeepSeekSearch": 5, "Eastmoney724": 5, "Sina724": 6,
    "YahooFinance": 6, "SeekingAlpha": 6, "Tavily": 7, "GoogleNews": 8,
    "Exa": 9, "Baidu": 10,
}


def _story_rank(item):
    """Lower is better: source signal, then Chinese, then dated, then snippet."""
    return (
        STORY_SOURCE_RANK.get(item.get("source", ""), 50),
        0 if item.get("lang") == "zh" else 1,
        0 if (item.get("published_at") or item.get("date")) else 1,
        0 if item.get("snippet") else 1,
    )


# ---------------------------------------------------------------------------
# Duplicate purge - cleaning same-story copies out of the STORED news
# ---------------------------------------------------------------------------
# Antonym pairs that must never be collapsed, however similar the wording.
# "Fed to hike" and "Fed to cut" share nearly every token but are opposite
# stories, and deleting one would destroy real news. Only applied when each
# headline picks ONE side: a headline mentioning both ("hike in September, cut
# by 2027") has no single polarity, so it does not trigger the guard - which is
# exactly the Citi case above.
ANTONYM_PAIRS = (
    ("hike", "cut"), ("hike", "cuts"), ("hikes", "cut"), ("hikes", "cuts"),
    ("raise", "cut"), ("raise", "cuts"), ("raises", "cut"), ("raises", "cuts"),
    ("raise", "lower"), ("raises", "lowers"),
    ("rise", "fall"), ("rises", "falls"),
    ("up", "down"),
    ("beat", "miss"), ("beat", "misses"), ("beats", "miss"), ("beats", "misses"),
    ("profit", "loss"), ("profits", "losses"),
    ("surge", "plunge"), ("surges", "plunges"),
    ("gain", "loss"), ("gains", "losses"),
    ("upgrade", "downgrade"), ("upgrades", "downgrades"),
    ("buy", "sell"), ("buys", "sells"),
    ("加息", "降息"), ("上调", "下调"), ("增长", "下降"),
    ("盈利", "亏损"), ("买入", "卖出"), ("涨停", "跌停"),
)
# Plural forms are listed explicitly rather than stemmed. A trailing-s strip
# looks harmless until it turns "loss" into "los" and "misses" into "misse",
# silently disabling the very guard that is supposed to protect real news.


def _opposite_polarity(a, b):
    """True when two token sets state opposite directions of the same thing."""
    for x, y in ANTONYM_PAIRS:
        ax, ay = x in a, y in a
        bx, by = x in b, y in b
        if (ax + ay == 1) and (bx + by == 1) and (ax != bx):
            return True
    return False


def _duplicate_similarity(a, b):
    """max(containment, jaccard): containment catches "same headline, extra
    words", which is the usual reworded-syndication case."""
    return max(_containment(a, b), _jaccard(a, b))


# Ticker-like symbols: HUIZ, MAAS, CRD.A, NASDAQ. Used to stop template pages
# merging. A dry run over the live DB showed why this is essential: the titles
#     "Torrid Holdings Inc. (CURV) Stock Price, News, Quote & History"
#     "Maase Inc. (MAAS) Stock Price, News, Quote & History"
# score 0.667 - well over any sane threshold - because the generic Yahoo
# template supplies nearly every token and the company name is the only thing
# that varies. Deleting one would destroy a different company's news.
_SYMBOL_RE = re.compile(r"\b[A-Z]{2,6}(?:\.[A-Z])?\b")


def _symbols(title):
    return set(_SYMBOL_RE.findall(title or ""))


def _conflicting_symbols(title_a, title_b):
    """True when both titles name a symbol and they are DIFFERENT symbols."""
    sa, sb = _symbols(title_a), _symbols(title_b)
    return bool(sa and sb and not (sa & sb))


# Institutions that ACT in a headline. Two titles naming different actors are
# different news even when they share the subject and the analyst vocabulary:
#     "Citi Downgrades Qifu Technology (QFIN) to Sell, Cuts Target Price to $8"
#     "BofA cuts Qifu Technology stock price target to $11 on earnings outlook"
# score 0.6+ on the shared subject alone, and merging them would delete a real
# story. A false block here is harmless (a duplicate is merely kept), so the
# list is deliberately generous and matched on exact tokens.
ACTOR_TOKENS = frozenset({
    "citi", "citigroup", "jpmorgan", "bofa", "goldman", "morgan", "stanley",
    "ubs", "hsbc", "deutsche", "barclays", "nomura", "jefferies", "wedbush",
    "piper", "rbc", "mizuho", "macquarie", "bernstein", "cowen", "oppenheimer",
    "keybanc", "baird", "stifel", "truist", "wells", "fargo", "scotiabank",
    "fed", "pboc", "ecb", "boj", "csrc", "sec", "imf", "moody", "fitch",
    "sp", "s&p",
})


def _conflicting_actors(a, b):
    """True when both token sets name an actor and none in common."""
    aa, ab = ACTOR_TOKENS & a, ACTOR_TOKENS & b
    return bool(aa and ab and not (aa & ab))


def _dup_pair_matches(row_a, row_b, allow_pushed_victim=False):
    """Do these two STORED rows describe the same story?

    Every guard is checked against the pair directly - never through a chain of
    intermediate rows. The first dry run clustered transitively via a seed, so
    A~B and B~C pulled in A and C even when they were unrelated companies.

    `allow_pushed_victim` is for the archive clean-up: when several DELIVERED
    rows are the same event (the 8-outlets-one-announcement case), the event is
    still represented by the kept row, so the extra delivered copies may go.
    """
    title_a, title_b = row_a[4] or "", row_b[4] or ""
    if _conflicting_symbols(title_a, title_b):
        return False
    ta, tb = story_tokens(title_a), story_tokens(title_b)
    if not ta or not tb:
        return False
    if _opposite_polarity(ta, tb):
        return False
    if _conflicting_actors(ta, tb):
        return False
    if min(len(ta), len(tb)) < 3:
        return ta == tb
    return _duplicate_similarity(ta, tb) >= DUP_PURGE_SIMILARITY


# Column order of the rows find_duplicate_groups() works with.
_DUP_COLS = ("id, ticker, source, lang, "
             "COALESCE(NULLIF(title_en, ''), title_raw, ''), "
             "importance, pushed, first_seen, url")


def _dup_keep_rank(row):
    """Lower is better. A PUSHED row is real delivery history and always wins;
    then importance; then the source-signal order; then the earliest sighting."""
    _id, _ticker, source, lang, _title, importance, pushed, first_seen, _url = row
    return (
        0 if pushed else 1,
        -(importance if isinstance(importance, int) else 0),
        STORY_SOURCE_RANK.get(source or "", 50),
        0 if lang == "zh" else 1,
        first_seen or "",
    )


def find_duplicate_groups(conn, ticker=None, allow_pushed_victims=False):
    """Cluster stored rows into same-story groups.

    Returns a list of {"keeper": row, "victims": [rows]}. A row that was PUSHED
    is normally never a victim: it records something actually delivered, and
    deleting it would make the browse view disagree with what was sent. If a
    cluster holds several pushed rows, all are kept and only the unpushed extras
    go - unless `allow_pushed_victims`, where the extra DELIVERED copies of one
    event are removed as well (the kept row still represents that event, so
    nothing about the delivery record is lost).
    """
    sql = f"SELECT {_DUP_COLS} FROM news"
    params = ()
    if ticker:
        sql += " WHERE ticker=?"
        params = (ticker,)
    rows = conn.execute(sql, params).fetchall()

    by_ticker = {}
    for r in rows:
        by_ticker.setdefault(r[1], []).append(r)

    groups = []
    for _tk, items in by_ticker.items():
        clusters = []
        for r in items:
            placed = False
            for cl in clusters:
                if _dup_pair_matches(r, cl["seed"]):
                    cl["rows"].append(r)
                    placed = True
                    break
            if not placed:
                clusters.append({"seed": r, "rows": [r]})
        for cl in clusters:
            if len(cl["rows"]) < 2:
                continue
            keeper = min(cl["rows"], key=_dup_keep_rank)
            # Re-check every candidate against the KEEPER, not against whatever
            # seed happened to start the cluster: the greedy pass can chain
            # unrelated rows together, and it is the keeper that survives.
            victims = [r for r in cl["rows"]
                       if r is not keeper
                       and (allow_pushed_victims or not r[6])
                       and _dup_pair_matches(keeper, r)]
            if victims:
                groups.append({"keeper": keeper, "victims": victims,
                               "cluster_size": len(cl["rows"])})
    return groups


def purge_duplicates(conn, ticker=None, dry_run=False):
    """Delete stored same-story duplicates, keeping the best copy of each.

    Returns (removed_count, groups). With dry_run the connection is only read.
    """
    groups = find_duplicate_groups(conn, ticker=ticker)
    victims = [r for g in groups for r in g["victims"]]
    if victims and not dry_run:
        conn.executemany("DELETE FROM news WHERE id=?", [(r[0],) for r in victims])
        conn.commit()
    return len(victims), groups


def _readonly_db():
    """The REAL database, opened read-only.

    Needed because _db() returns an empty :memory: database under --no-write,
    so a "dry run" through it would cheerfully report nothing to do no matter
    what the real database holds.
    """
    return sqlite3.connect(f"file:{DB_FILE}?mode=ro", uri=True, timeout=30)


def _print_duplicate_groups(groups, removed, dry_run):
    """Human-readable report of what was (or would be) removed."""
    if not groups:
        print("  [purge-dups] no same-story duplicates found.")
        return
    verb = "would remove" if dry_run else "removed"
    print(f"  [purge-dups] {len(groups)} duplicate group(s); "
          f"{verb} {removed} row(s).")
    for g in groups[:20]:
        k = g["keeper"]
        print(f"    keep [{k[1]}/{k[2]}] {(k[4] or '')[:78]}")
        for v in g["victims"]:
            print(f"    drop [{v[1]}/{v[2]}] {(v[4] or '')[:78]}")
    if len(groups) > 20:
        print(f"    ... and {len(groups) - 20} more group(s)")
    # Stable machine-readable line for the panel, which sizes the job with a
    # dry run and then asks the user before deleting anything. Parsing the
    # prose above would break the moment the wording changed.
    print(f"  [purge-dups] GROUPS={len(groups)} ROWS={removed}")


def regroup_events(conn, ticker=None, dry_run=True, config=None, secrets=None,
                   max_rows=60):
    """
    Collapse the ARCHIVE's same-event rows with the AI (one call per ticker).

    Needed because the archive predates the one-row-per-event pipeline: a single
    announcement stored from 12 outlets stays as 12 rows until retention expires,
    and no mechanical rule can merge them safely - the strict matcher rightly
    refuses (those rows are worded very differently), while a looser same-day
    rule starts merging genuinely distinct stories (three separate Fed remarks,
    a data release and its revision).

    Returns (groups, victims, error). With dry_run the database is only read.
    """
    if conn is None:
        return [], [], "no database"
    key = (secrets or {}).get("ai_api_key", "")
    if not key:
        return [], [], "no AI key configured"
    config = config or {}
    sql = ("SELECT id, ticker, COALESCE(NULLIF(title_raw,''), title_en), importance,"
           " pushed, first_seen FROM news")
    params = ()
    if ticker:
        sql += " WHERE ticker=?"
        params = (ticker,)
    sql += " ORDER BY first_seen DESC"
    rows = conn.execute(sql, params).fetchall()
    by_ticker = {}
    for r in rows:
        by_ticker.setdefault(r[1], []).append(r)

    base = config.get("ai_base_url") or DEFAULT_AI_BASE
    model = config.get("ai_model") or DEFAULT_AI_MODEL
    groups, victims = [], []
    for tk, items in sorted(by_ticker.items()):
        if len(items) < 2:
            continue
        batch = items[:max_rows]
        listing = [{"id": r[0], "date": str(r[5])[:10], "title": (r[2] or "")[:180]}
                   for r in batch]
        prompt = (
            "Group these stored news headlines into EVENTS. Two headlines belong "
            "to the same event when they report the SAME thing happening - a "
            "regulator's announcement covered by several outlets, the same data "
            "release, the same filing. Being about the same topic or industry is "
            "NOT the same event; a different fact, a different date or a "
            "different actor is a different event.\n"
            'Return ONLY {"groups": [[id, id, ...], [id], ...]} listing EVERY id '
            "exactly once. Put a single id in its own group when it is its own "
            "event.\n\nHEADLINES:\n" + json.dumps(listing, ensure_ascii=False))
        content = _chat(base, model, key,
                        "You are a precise JSON-returning news editor.", prompt,
                        allow_ai=True)
        parsed = _parse_json_object(content) if content else None
        if not parsed or not isinstance(parsed.get("groups"), list):
            return groups, victims, f"AI returned nothing usable for {tk}"
        known = {r[0]: r for r in batch}
        seen_ids = set()
        for grp in parsed["groups"]:
            ids = []
            for x in (grp if isinstance(grp, list) else [grp]):
                try:
                    i = int(x)
                except (TypeError, ValueError):
                    continue
                if i in known and i not in seen_ids:
                    ids.append(i)
                    seen_ids.add(i)
            if len(ids) < 2:
                continue
            members = [known[i] for i in ids]
            keeper = min(members, key=lambda r: (0 if r[4] else 1, -(r[3] or 0)))
            drop = [r for r in members if r is not keeper]
            groups.append({"ticker": tk, "keeper": keeper, "victims": drop})
            victims.extend(drop)
        # Rows the model forgot are left alone on purpose (never delete on a gap).
    if victims and not dry_run:
        conn.executemany("DELETE FROM news WHERE id=?", [(v[0],) for v in victims])
        conn.commit()
    return groups, victims, ""


def dedupe_same_story(items):
    """
    Collapse the SAME story arriving from several sources into one primary
    item (the per-source hash cannot see across sources, and the AI folding
    runs too late to stop the digest filling with four copies of one earnings
    release). Keeps the best-sourced copy per story, marks the rest
    `_superseded` - they are still analysed and stored for browsing, but they
    can never occupy a digest seat. Returns (kept, collapsed_count).
    """
    clusters = []  # list of {"tokens": set, "title": str, "ticker": str, "members": [items]}
    for it in items:
        raw_title = it.get("title", "") or ""
        tok = story_tokens(raw_title)
        it["_story_tokens"] = tok
        placed = False
        if tok:
            for cl in clusters:
                # Only compare within a ticker: the same sector headline under
                # two tickers is a relevance problem, not a duplicate one.
                if cl["ticker"] != it.get("ticker"):
                    continue
                if _conflicting_symbols(raw_title, cl["title"]):
                    continue
                if (_opposite_polarity(tok, cl["tokens"])
                        or _conflicting_actors(tok, cl["tokens"])):
                    continue
                if _same_story(tok, cl["tokens"]):
                    cl["members"].append(it)
                    placed = True
                    break
        if not placed:
            clusters.append({"tokens": tok, "title": raw_title,
                             "ticker": it.get("ticker"), "members": [it]})
    kept, collapsed = [], 0
    for cl in clusters:
        primary = min(cl["members"], key=_story_rank)
        kept.append(primary)
        sup_sids = list(primary.get("_superseded_staging_ids") or [])
        for it in cl["members"]:
            if it is not primary:
                it["_superseded"] = True
                if it.get("_staging_id"):
                    sup_sids.append(it["_staging_id"])
                collapsed += 1
        if sup_sids:
            primary["_superseded_staging_ids"] = sup_sids
    return kept, collapsed


# Legal-entity forms that never identify a company on their own. Stripped to
# derive the name a headline actually uses ("Toyota Motor Corporation" ->
# "Toyota Motor").
_NAME_ENTITY_SUFFIX_RE = re.compile(
    r"(?i)\b(inc|corp|corporation|ltd|limited|holdings?|group|company|co|plc|"
    r"sa|se|nv|ag|lp|llc|berhad|bhd|kk|s\.?a\.?)\b\.?")

# Industry/descriptor words that follow (or precede) a distinctive brand token.
# "Toyota Motor" -> the remainder "Motor" is a descriptor, so "Toyota" is the
# headline name. This list is deliberately about corporate/industry form, never
# about ownership: a wrong short form creates false positives.
_NAME_DESCRIPTOR_WORDS = frozenset("""
motor motors automotive air airlines airways lines air lines rail systems
industries industrial enterprises pharmaceuticals pharmaceutical pharma
telecom telecommunications energy media entertainment resources materials
networks network solutions brands foods food beverages beverage software
labs laboratories partners trust platforms technologies technology
wholesale stores retail holdings insurance financial bancorp
broker brokers brokerage advisors ventures markets exchange wealth asset assets management
""".split())

def _wordlist(block):
    """Split a multiline wordlist into lowercase tokens, ignoring # comments."""
    out = set()
    for line in (block or "").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.update(w.lower() for w in line.split())
    return frozenset(out)


# Additional words that must never become a standalone alias: they are either
# ordinary English, a geography, or a whole-sector noun that would make any
# industry story look like company news ("solar", "bank", "energy").
_GENERIC_ALIAS_EXTRA = _wordlist("""
africa america american asia asian australia britain british canada canadian
china chinese europe european france french general germany german global hong
india indian japan japanese korea korean singapore taiwan uk united world
worldwide bank banking bancorp broker brokers brokerage advisors asset assets
capital credit credits energy exchange financial fintech
foods fund gold growth health healthcare home industries industry insurance
international investment investments management markets media national natural
oil power public retail securities solar steel storage technology tech telecom
digital cloud data mobile online platform platforms utilities ventures wealth
wholesale chase gamble first
# Common given names: "Charles Schwab" may derive "Schwab", never "Charles"
# (King Charles is not a brokerage story).
charles john james william george henry david michael robert thomas richard
daniel joseph andrew edward peter paul mary anne elizabeth
# Animal/ordinary-word brand tokens: the short form of "Tiger Brokers" is
# "Tiger", and "One Day Tiger Safari" is not a brokerage story. The full phrase
# still matches; only the standalone token is refused.
tiger moomoo
""")


def _alias_is_usable(value):
    """A derived short name is usable when it is a real, distinctive token."""
    text = str(value or "").strip()
    if len(text) < 4:
        return False
    low = text.lower()
    if low in _NAME_DESCRIPTOR_WORDS or low in _GENERIC_ALIAS_EXTRA:
        return False
    # The generic/prose lists are defined below this function; resolve them at
    # CALL time so module import order does not matter. PROSE_COLLISION_WORDS
    # is deliberately NOT checked here: a word-like company name ("Visa") is
    # still the company's own name - mentions_company() applies the extra
    # corporate-context requirement for those.
    if low in _GENERIC_NAME_WORDS:
        return False
    return True


def _latin_name_variants(name):
    """
    Every safe way a headline may refer to one Latin-script company name.

    The old matcher only stripped a tiny suffix list, so the OFFICIAL name
    ("Ford Motor Company", "Toyota Motor Corporation", "LVMH Moet Hennessy
    Louis Vuitton SE", "Amazon.com, Inc.") never matched the short form a
    headline uses. Measured on 22 S&P-style headlines, 12 were rejected as
    "unrelated" - the single biggest quality loss for a non-Chinese watchlist.

    Derived forms, each guarded by _alias_is_usable:
      * the name itself, minus a leading "The" and a domain-ish tail (.com)
      * the name with legal-entity suffixes removed
      * an ALL-CAPS acronym head (LVMH)
      * the first token when everything after it is a descriptor
        (Toyota Motor -> Toyota)
      * compound brand prefix when a single token ends in Fintech/Insurtech/Tech
        (LexinFintech -> Lexin)
      * a distinctive final token (Walt Disney -> Disney, Charles Schwab ->
        Schwab). This is a heuristic and the guard list is what keeps it safe.
    """
    raw = re.sub(r"\s+", " ", str(name or "")).strip(" .,&")
    if not raw or is_chinese(raw):
        return []
    found, seen = [], set()

    def add(value):
        value = re.sub(r"\s+", " ", str(value or "")).strip(" .,&")
        value = re.sub(r"(?i)^the\s+", "", value)
        if not value or not _alias_is_usable(value):
            return
        key = value.lower()
        if key not in seen:
            seen.add(key)
            found.append(value)

    add(raw)
    core = re.sub(r"\s+", " ", _NAME_ENTITY_SUFFIX_RE.sub(" ", raw)).strip(" .,&")
    # "Amazon.com" -> "Amazon": the domain tail survives suffix stripping.
    core = re.sub(r"(?i)\.(com|net|org|co|cn|hk|us)$", "", core).strip(" .,&")
    add(core)
    words = [w for w in core.split() if w.lower() not in ("&", "and", "of", "the")]
    if words:
        first = words[0]
        rest = words[1:]
        if first.isupper() and len(first) >= 2:
            add(first)
        if rest and all(w.lower() in _NAME_DESCRIPTOR_WORDS for w in rest):
            add(first)
        # Compound brand stem: "LexinFintech" -> "Lexin" (headlines routinely
        # drop the "Fintech" / "Insurtech" suffix).
        m_comp = re.match(r"^([A-Za-z]{5,}?)(?:fintech|insurtech|tech)$",
                          first, re.IGNORECASE)
        if m_comp and not rest:
            add(m_comp.group(1))
        if len(words) >= 2:
            last = words[-1]
            if len(last) >= 5 and last.lower() not in _NAME_DESCRIPTOR_WORDS:
                add(last)
            # Two-word brand names: the first token is usually the headline
            # form ("Exxon profit", "JPMorgan raises forecast", "Goldman
            # cuts"), so add it when it is distinctive. The common-given-name
            # blocklist keeps "Charles" from becoming a Schwab alias.
            first = words[0]
            if len(words) == 2 and len(first) >= 5:
                add(first)
    return found


def _company_name_tokens(names):
    """
    Normalised, abbreviated forms of the company's OWN names used for the
    relevance check.

    CJK names are kept whole (the CJK substring guard in _term_in_text decides
    those). Latin names go through _latin_name_variants, so an official legal
    name also matches the short form a headline uses. Short forms are at least
    4 characters, so a bare 'LU'/'YB' ticker cannot make every article match.
    """
    out = set()
    for nm in names:
        nm = re.sub(r"\s+", " ", str(nm or "").strip())
        if not nm:
            continue
        if is_chinese(nm):
            out.add(nm.lower())
            continue
        for variant in _latin_name_variants(nm):
            out.add(variant.lower())
    return out


# Latin words that look like a company name inside a longer phrase but are not
# a company mention on their own.
_GENERIC_NAME_WORDS = {
    "china", "chinese", "automotive", "insurance", "holdings", "holding",
    "technology", "technologies", "financial", "finance", "systems", "group",
    "global", "digital", "online", "national", "international", "bank",
    "capital", "consumer", "credit", "loan", "loans", "technology",
}


def mentions_company(hay, names):
    """
    Does this text actually mention the company (by its own name/aliases)?

    This is the gate that keeps sector news with no connection to the stock
    out of the per-ticker digest - the 'El Niño is redrawing the insurance
    industry's risk map' class of item. Terms are matched with _term_in_text,
    which rejects coincidental CJK substrings, and short Latin names are only
    accepted when they appear as a whole word in a meaningful phrase.
    """
    if not hay:
        return False
    for name in _company_name_tokens(names):
        if is_chinese(name):
            if _term_in_text(name, hay):
                return True
            continue
        if len(name) < 4:
            continue
        if name in _GENERIC_NAME_WORDS:
            continue
        if not re.search(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", hay):
            continue
        # A name token that is also ordinary English prose ("five", "open",
        # "play", "love", "true") is not evidence on its own - "Five reasons the
        # rally may stall" was matching Five Below. Require a market-story signal
        # in the same headline, or symbol-style usage.
        if name.lower() in PROSE_COLLISION_WORDS:
            if not (any(re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", hay)
                        for w in CORPORATE_CONTEXT_WORDS)
                    or _formal_symbol_form(name.lower(), hay)):
                continue
        return True
    return False


# Sector vocabularies for the optional sector_watch tier. Deliberately
# NARROW multi-character phrases: a bare 保险 or 汽车 would match half of
# everything and re-create the noise this tier exists to contain.
SECTOR_VOCAB = (
    (("保险", "insur"), ["保险业", "险企", "保险法", "保险中介", "偿付能力",
                         "insurance industry", "insurers", "insurer",
                         "insurance regulator"]),
    (("汽车", "automotive", "auto"), ["汽车行业", "车企", "整车", "零部件",
                                       "automakers", "auto parts",
                                       "automotive industry"]),
    (("助贷", "信贷", "消费金融", "lending", "fintech"),
     ["助贷", "消费金融", "互联网贷款", "小额贷款", "贷款余额",
      "loan facilitation", "consumer lending", "assisted loans"]),
    (("房地产", "property", "real estate"), ["房地产", "房企", "地产"]),
)


def sector_tokens_for(meta):
    """Sector phrases that apply to this company (see SECTOR_VOCAB)."""
    names = [str(meta.get("name_zh") or ""), str(meta.get("name_en") or "")]
    names += [str(x) for x in (meta.get("aliases_zh") or [])]
    names += [str(x) for x in (meta.get("subsidiaries_zh") or [])]
    names += [str(x) for x in (meta.get("subsidiaries_other") or [])]
    names += [str(x) for x in (meta.get("keywords") or [])]
    hay = " ".join(names).lower()
    out = []
    for triggers, tokens in SECTOR_VOCAB:
        if any(t.lower() in hay for t in triggers):
            for tok in tokens:
                if tok not in out:
                    out.append(tok)
    return out[:6]


def resolve_relevance(meta):
    """
    Build the relevance context for one ticker:
      names    - the company's own names/aliases, the only ones that count as
                 a real mention (subsidiaries are NOT company names)
      domains  - its discovered websites
      strict   - True when a source query contains ONLY company-specific names
      strong   - True when the source is a company-lookup source at all
      sector_tokens - narrow sector phrases for the sector_watch tier
    """
    names = [str(meta.get("name_zh") or ""), str(meta.get("name_en") or "")]
    names += [str(x) for x in (meta.get("aliases_zh") or [])]
    # English aliases/brands are first-class now: a legal name like "Toyota
    # Motor Corporation" cannot match the headline form "Toyota", and aliases
    # are the only reliable way to supply that (see _latin_name_variants).
    names += [str(x) for x in (meta.get("aliases_en") or [])]
    names = [n.strip() for n in names if n and n.strip()]
    # Subsidiary/brand names (分期乐, Fenqile, 奇富借条, 360数科...) PLUS safe
    # discovered `keywords` (discover_brands writes brand names like 平安普惠,
    # 平安陆金所, 元保数科 into `keywords` and build_zh_terms searches them;
    # previously resolve_relevance ignored `keywords`, so results found via
    # those brands were immediately discarded as "unrelated").
    subs = [
        str(x).strip() for x in ((meta.get("subsidiaries_zh") or [])
                                 + (meta.get("subsidiaries_other") or []))
        if x and str(x).strip()]
    sub_seen = {s.lower() for s in subs} | {n.lower() for n in names}
    for kw in (meta.get("keywords") or []):
        v = str(kw or "").strip()
        if not v or v.lower() in sub_seen:
            continue
        if "http" in v.lower() or re.fullmatch(r"[a-z0-9.\-]+\.[a-z]{2,}", v.lower()):
            continue
        if is_chinese(v):
            if len(v) < 2 or re.search(r"\s", v):
                continue
            if any(w in v for w in _QUERY_WORDS) or is_generic_term(v):
                continue
        else:
            if re.fullmatch(r"[A-Za-z0-9.\-]{1,8}", v) and v.upper() == v:
                continue
            if not _alias_is_usable(v):
                continue
        sub_seen.add(v.lower())
        subs.append(v)
    return {
        "names": names,
        "subsidiary_names": subs,
        "domains": build_site_domains(meta),
        "ticker": str(meta.get("ticker") or ""),
        "sector_tokens": sector_tokens_for(meta),
        "strict": False,
        "strong": bool(names),
    }


# Known homonym organizations that collide with short ADR tickers in English
# financial headlines (e.g. Korea's LG spin-off LX Group: LX Semicon, LX Pantos,
# LX Hausys, LX International, LX MMA; Super Bowl LX; unrelated Chinese surname
# "Lu <Given>").
_TICKER_HOMONYM_PATTERNS = {
    "lx": re.compile(
        r"\blx\s+(?:semicon|pantos|hausys|international|mma|mdi|group|"
        r"holdings\s+corp|giornata)\b|\bsuper\s+bowl\s+lx\b", re.IGNORECASE),
}

# Brand-level homonym vetoes applied BEFORE name matching so high-volume
# unrelated homonyms cannot slip in through `mentions_company(title, names)`:
#   * YB ("Yuanbao" / "元保"): Tencent's AI chatbot/search product "Tencent
#     Yuanbao" (腾讯元宝 / Yuanbao Search / Yuanbao-Reranker) and Chinese price
#     strings like "445元保一年" / "1元保卫战" (digit + 元保).
#   * CAAS ("恒隆"): Hong Kong's Hang Lung Properties (恒隆地产 / 恒隆广场).
_YB_TENCENT_RE = re.compile(
    r"腾讯元宝|騰訊元寶|"
    r"\byuanbao[\s\-]+(?:search|reranker|ai|chatbot|assistant|app|model)\b|"
    r"\btencent(?:'s)?\s+(?:ai\s+)?(?:chatbot\s+)?yuanbao\b|"
    r"\byuanbao\b.{0,24}\b(?:tencent|deepseek|wechat|qq\s+browser)\b",
    re.IGNORECASE,
)
_YB_PRICE_PHRASE_RE = re.compile(r"[0-9一二三四五六七八九十百千万萬]\s*元\s*保")
_YB_INSURANCE_CONTEXT_RE = re.compile(
    r"元保(?:集团|保险|科技|数科|香港|科创|有限公司|\(|（)|"
    r"yuanbao\s+inc|\bnasdaq:\s*yb\b|\(yb\)",
    re.IGNORECASE,
)
_CAAS_HANGLUNG_RE = re.compile(r"恒隆地产|恒隆地產|恒隆广场|恒隆廣場|恒隆物业|恒隆物業")
_CAAS_AUTO_RE = re.compile(r"汽车|汽車|转向|轉向|中汽|湖北恒隆|荆州恒隆|caas", re.IGNORECASE)


def _is_brand_homonym_collision(ticker_l, raw_title, hay):
    """True when a headline clearly refers to an unrelated namesake."""
    if ticker_l == "yb":
        if _YB_TENCENT_RE.search(raw_title) or _YB_TENCENT_RE.search(hay):
            if not _YB_INSURANCE_CONTEXT_RE.search(raw_title):
                return True
        if ("元保" in raw_title and _YB_PRICE_PHRASE_RE.search(raw_title)
                and not _YB_INSURANCE_CONTEXT_RE.search(raw_title)):
            # Strip digit+元保 occurrences; if no real 元保 mention remains, reject.
            cleaned = _YB_PRICE_PHRASE_RE.sub("", raw_title)
            if "元保" not in cleaned:
                return True
    elif ticker_l == "caas":
        if _CAAS_HANGLUNG_RE.search(raw_title) and not _CAAS_AUTO_RE.search(raw_title):
            return True
    return False


def passes_relevance(item, meta, resolved):
    """
    How relevant is this item to the company? Returns:

      'company'   - the text mentions the company's own names/aliases, its
                    ticker as a whole word, or one of its domains. Always kept.
      'sector'    - a SECTOR story (the company's business area, no mention of
                    the company). Kept only when the caller enables the
                    separately-capped sector_watch tier, or when the query
                    itself was company-specific; otherwise dropped. This is
                    the 'El Niño is redrawing the insurance industry's risk
                    map' class of item.
      'unrelated' - nothing to do with the company or its sector. Dropped, and
                    never sent to the AI.
    """
    # Official primary-exchange filings fetched by exact CIK / HKEX stockId are
    # unambiguously about the company (an HKEX title like "董事會會議日期..."
    # does not repeat the issuer's name inside the document title).
    if str(item.get("source") or "") in ("SEC", "HKEX"):
        return "company"
    hay = " ".join(str(item.get(k) or "") for k in ("title", "snippet")).lower()
    raw_title = strip_outlet_tail(item.get("title"))
    title_l = raw_title.lower()
    ticker = str(item.get("ticker") or "").lower()
    if _is_brand_homonym_collision(ticker, raw_title, hay):
        return "unrelated"
    # The NAME must be in the TITLE. Matching title+snippet let an aggregator
    # page qualify through its sidebar: a Yahoo Finance page headed "Yiren Digital
    # Ltd. (YRD) Stock Price..." was stored as LX news because its excerpt listed
    # LexinFintech among related tickers. A snippet-only mention is at most a
    # SECTOR signal now (kept only when sector_watch is on) - and unnamed sector
    # regulation reaches the digest through the industry-theme source instead.
    if mentions_company(title_l, resolved["names"]):
        return "company"
    # A subsidiary/brand mention (分期乐, Fenqile, 奇富借条, 平安普惠) in the title
    # is a real company mention: the news is about the stock's own business.
    if mentions_company(title_l, resolved.get("subsidiary_names") or []):
        return "company"
    snippet_only = mentions_company(hay, resolved["names"]) or \
        mentions_company(hay, resolved.get("subsidiary_names") or [])
    # The ticker must appear in the TITLE. Matching it anywhere in the page text
    # let one- and two-letter symbols collide with ordinary words in a noisy
    # excerpt ("lx", "lu", "yb"), which is how unrelated pages were classified
    # as being about the company.
    #
    # A SHORT ALPHABETIC TICKER IS USUALLY AN ENGLISH WORD, and that is not
    # limited to one or two letters. Measured with real US tickers:
    #   OPEN (Opendoor): "Markets open higher as inflation cools"  -> company
    #   KEY  (KeyCorp):  "Key question for markets in 2027"        -> company
    #   ALL  (Allstate): "All eyes on the Fed this week"           -> company
    #   NOW  (ServiceNow): "Now is the time to buy bonds"          -> company
    #   FIVE (Five Below): "Five reasons the rally may stall"      -> company
    # Each would have been stored and pushed as news about that holding. So for
    # any ticker of up to 5 Latin letters, the symbol only counts when the
    # headline ALSO looks like a market story (a corporate/finance word) or uses
    # a formal symbol form - "OPEN reports Q3 results", "KeyCorp (KEY) announces
    # buyback", "NASDAQ:OPEN", "$KEY". Longer symbols (LexinFintech, AAPL) and
    # any symbol containing a digit or dot (0700.HK, BRK.B) are unambiguous.
    ticker = str(item.get("ticker") or "").lower()
    if ticker and re.search(r"(?<![a-z0-9])" + re.escape(ticker) + r"(?![a-z0-9])", title_l):
        homonym_re = _TICKER_HOMONYM_PATTERNS.get(ticker)
        if homonym_re and homonym_re.search(raw_title):
            pass
        else:
            ambiguous = (len(ticker) <= 2) or (ticker in PROSE_COLLISION_WORDS)
            if not ambiguous:
                return "company"
            if _formal_symbol_form(ticker, title_l):
                return "company"
            # For 1-2 letter tickers (LU, LX, YB), require ALL-CAPS symbol usage
            # in the original headline AND a corporate context word. That blocks
            # person surnames ("Lu Zhiqiang resigns as chairman") and ordinary
            # words while keeping real ticker headlines ("LU reports Q3 results",
            # "LU reverse split takes effect").
            caps_ok = (len(ticker) > 2) or bool(re.search(
                r"(?<![A-Za-z0-9])" + re.escape(ticker.upper()) + r"(?![A-Za-z0-9])",
                raw_title))
            if caps_ok and any(re.search(r"(?<![a-z0-9\-])" + re.escape(w) + r"(?![a-z0-9\-])", title_l)
                               for w in CORPORATE_CONTEXT_WORDS):
                return "company"
    url_hosts = [h for h in (_host_of(item.get("url") or ""),
                             _host_of(item.get("origin") or "")) if h]
    for domain in resolved["domains"]:
        d = (domain or "").strip().lower().removeprefix("www.")
        if not d:
            continue
        if any(h == d or h.endswith("." + d) for h in url_hosts):
            return "company"
        if re.search(r"(?<![a-z0-9.\-])" + re.escape(d) + r"(?![a-z0-9.\-])", hay):
            return "company"
    # Not about the company by name. Sector vocabularies are deliberately
    # narrow: broad words like 金融/监管 alone would match almost everything.
    if resolved["sector_tokens"] and any(t in hay for t in resolved["sector_tokens"]):
        return "sector"
    if snippet_only:
        # Named only in the page text (a sidebar, a related-tickers list).
        return "sector"
    if resolved["strict"] and resolved["strong"]:
        # The query itself was company-specific, so a result from it is at
        # least on the company's sector. Flag it as sector, never as company.
        return "sector"
    return "unrelated"


def ingest_items(conn, all_new, source, items, ticker, since_dt, max_age_hours,
                 relevance_resolved=None, sector_watch=False, sector_items=None,
                 run_start=None, report=None):
    """
    Fold one source's raw results into the DB / all_new for a ticker.

    Every source goes through the SAME gate order:
      1. delta filter (pub_dt < since_dt -> too old for this source)
      2. story_tokens computed once, reused by relevance, dedup and the
         repeat gate downstream
      3. hard freshness backstop (MAX_NEWS_AGE_HOURS, or per-item override
         for rolling-window corporate/HK sources)
      4. RELEVANCE: does it mention the company, or is it merely its sector?
      5. exact per-source dedup (the source+url hash in `seen`)
    Returns the number of items accepted into `all_new`. `report` collects drop
    counts for the run log so it is visible WHY items disappear.
    """
    accepted = 0
    rep = report if report is not None else {}
    # Normalized titles already stored for this ticker (recent window), so the
    # SAME story arriving again under a new URL is not stored a second time.
    # Looked up once per source per ticker and extended as we accept items, so
    # duplicates inside one batch are caught too.
    stored_titles = recent_stored_titles(conn, ticker)

    def bump(key):
        rep[key] = rep.get(key, 0) + 1

    for item in items:
        item["ticker"] = ticker
        # The caller's source is authoritative: a DeepSeek fan-out query
        # (Corp/HK/Press) returns items tagged DeepSeekSearch by the fetch
        # helper, and storing them all as "DeepSeekSearch" hid which query
        # found them.
        item["source"] = source
        raw_date = item.get("date", "")
        pub_dt = _parse_pub(raw_date)
        if _pub_before_since(raw_date, pub_dt, since_dt):
            bump("older_than_delta")
            continue
        if not item.get("_story_tokens"):
            item["_story_tokens"] = story_tokens(item.get("title", ""))
        item_max_age = item.get("_max_age_hours", max_age_hours)
        if _is_stale_item(item, item_max_age):
            bump("stale")
            continue
        if relevance_resolved is not None:
            verdict = passes_relevance(item, None, relevance_resolved)
            if verdict == "unrelated":
                bump("unrelated")
                continue
            if verdict == "sector":
                if not sector_watch:
                    bump("sector_off")
                    continue
                item["_sector"] = True
        title_key = normalize_title(item.get("title", ""))
        if title_key and title_key in stored_titles:
            bump("same_title")
            continue
        item["published_at"] = _normalize_pub(item.get("date", ""))
        if run_start:
            item["first_seen"] = run_start
        # The junk-host gate checks BOTH the link and the origin outlet: for a
        # Google News item the link is an opaque news.google.com/rss/articles/...
        # wrapper, so a content farm was only visible in `origin`. And it runs
        # HERE, before the seen mark: previously insert_news rejected the row
        # after mark_seen had already committed, leaving a hash that blocked the
        # real article forever (and an item that was pushable yet absent from the
        # browser).
        if is_junk_url(item.get("url", "")) or is_junk_url(item.get("origin", "")):
            bump("junk_host")
            continue
        # Official regulatory filings (SEC / HKEX) are primary documents and
        # must not be dropped by prose junk patterns (e.g. "LLP" in auditor
        # changes, "03660.HK:" when short name is empty) or stale_fiscal_period
        # (late/amended annual reports).
        if source not in ("SEC", "HKEX"):
            # Claim-farming and quote/valuation template pages. These are not news
            # about the business ("Stockholder Alert: ... LLP Informs Investors of the
            # Qfin Holdings Class Action", "Lufax (LU) Stock Price, News, Quote &
            # History"). They were scoring 7 and reaching the digest, so they are
            # dropped here rather than stored and scored.
            if is_junk_content(f"{item.get('title', '')} {item.get('title_en', '')}"):
                bump("junk_content")
                continue
            # A headline that names a period which ended months ago is stale even if
            # the page claims today's date (the Q4 FY2025 transcript pushed on
            # 2026-11-10). Checked on the title because the date is what lied.
            if stale_fiscal_period(item.get("title", "")):
                bump("stale_period")
                continue
        if not is_new(conn, ticker, item["source"], item["id"], item["title"]):
            bump("already_seen")
            continue
        # Record the normalized title ONLY after all rejection gates pass, so a
        # dropped spam copy cannot poison a legitimate outlet's copy later in
        # the same batch.
        if title_key:
            stored_titles.add(title_key)
        # STAGED, not stored: the item waits here until the AI has grouped the
        # run's items into events, then only the canonical one is promoted into
        # `news` (see promote_run). `seen` is still marked now, so a re-fetch in
        # a later run cannot re-offer it.
        item["_run_id"] = run_start
        stage_item(conn, item)
        mark_seen(conn, ticker, item["source"], item["id"], item["title"],
                  item.get("url", ""))
        if sector_items is not None and item.get("_sector"):
            sector_items.append(item)
            bump("sector_kept")
        else:
            all_new.append(item)
            accepted += 1
    return accepted


# ---------------------------------------------------------------------------
# Company lookup + auto-discovery (the "alpha" config)
# ---------------------------------------------------------------------------
def term_quality(term):
    """
    How useful is this term for FINDING news? Lower is better.

    The single biggest recall problem was the budget: MAX_ZH_TERMS is 8 and
    discovery returns full legal entity names ("湖北恒隆汽车系统集团有限公司",
    "上海陆家嘴国际金融资产交易市场股份有限公司"), which pushed the short brand
    names that news actually uses ("分期乐", "平安普惠") out of the slots. A
    legal-registry name is a precise filter but a poor search term.

    Ranking: the company's own short name first, then brands/subsidiaries by
    length, then long legal names, then keywords (which are often market-data
    symbols like "YB.US" rather than search terms).
    """
    t = str(term or "").strip()
    if not t:
        return 99
    cjk = is_chinese(t)
    if cjk:
        n = len(t)
        if n <= 4:
            return 0          # brand-length: 乐信, 分期乐, 桔子理财, 元保
        if n <= 6:
            return 1          # short entity: 乐信集团, 元保科技
        if n <= 10:
            return 3
        return 5              # full legal name: 深圳分期乐网络科技有限公司
    # Latin terms: a brand name beats a long corporate name, and a bare
    # ticker/symbol ("YB.US", "LX") is not a search term at all. Latin terms
    # belong to build_en_terms(), not here.
    if re.fullmatch(r"[A-Za-z0-9.\-]{1,8}", t):
        return 9
    words = t.split()
    if len(words) >= 2:
        return 7              # "Huize Holding" - an EN term, not a ZH one
    return 8


def build_zh_terms(meta):
    """
    Chinese search terms from a company profile, ranked by usefulness.

    Sources: name_zh, aliases_zh, subsidiaries_zh, subsidiaries_other AND
    `keywords` - the lookup has always stored discovered keywords ("元保数科",
    "元保香港", "云犀科技", "平安陆金所") and this function simply ignored them, so
    names discovery had found were never searched.

    Ranking matters because the budget is only MAX_ZH_TERMS (8). Discovery
    returns full legal entity names ("湖北恒隆汽车系统集团有限公司"), and putting
    those first pushed the short brand names that headlines actually use
    ("分期乐", "平安普惠") out of the slots. Short brand-length names win.

    Latin terms are excluded here (they are handled by build_en_terms) - an
    English word in a Chinese query just dilutes it.
    """
    if not meta:
        return []
    candidates = []   # (rank, insertion order, term)

    def add(value, rank_hint=None):
        v = str(value or "").strip()
        if not v or not is_chinese(v):      # ZH list only
            return
        # Never spend a search slot on a query phrase ("奇富科技 新闻") or a
        # domain - those come from discovery's keyword field and match nothing
        # as a news term.
        if re.search(r"\s", v) and is_chinese(v):
            return
        if any(w in v for w in _QUERY_WORDS):
            return
        if is_generic_term(v) or v in ("恒隆",):
            return
        if "http" in v or re.fullmatch(r"[a-z0-9.\-]+\.[a-z]{2,}", v.lower()):
            return
        candidates.append((term_quality(v) if rank_hint is None else rank_hint,
                           len(candidates), v))

    add(meta.get("name_zh"), rank_hint=0)       # the company's own name always
    for key in ("aliases_zh", "subsidiaries_zh", "subsidiaries_other", "keywords"):
        for v in (meta.get(key) or []):
            add(v)
    # Stable sort by rank, keeping insertion order inside a rank, then dedupe.
    ordered, seen = [], set()
    for _, _, term in sorted(candidates, key=lambda c: (c[0], c[1])):
        if term.lower() in seen:
            continue
        seen.add(term.lower())
        ordered.append(term)
    return ordered[:MAX_ZH_TERMS]


def build_en_terms(meta):
    """
    Non-Chinese search terms from a company profile: short headline forms
    (Toyota Motor -> Toyota), explicit aliases_en (including ALL-CAPS brands
    like LVMH, TSMC, HSBC), name_en, subsidiaries_other and usable keywords.
    Used for Tavily and Google News EN, so company news is found even when it
    never mentions the ticker symbol or the Chinese name.
    """
    terms = []
    seen_low = set()

    def add(value, derived=False, explicit_alias=False):
        v = str(value or "").strip()
        if not v or is_chinese(v):
            return
        low = v.lower()
        if low in seen_low:
            return
        # Skip exchange-suffixed or numeric symbols ("YB.US", "06623.HK") and
        # 1-2 char ticker codes ("LX", "V"). Keep 3+ letter ALL-CAPS brand
        # acronyms ("LVMH", "TSMC", "HSBC") when explicitly aliased or derived.
        if re.fullmatch(r"[A-Z0-9.\-]{1,8}", v):
            is_brand_acronym = bool(re.fullmatch(r"[A-Z]{3,6}", v)) and (explicit_alias or derived)
            if not is_brand_acronym:
                return
        # Derived short forms and discovery keywords must pass the same guard
        # as the relevance matcher so generic words ("Fintech", "General") do
        # not become search queries.
        if derived and not _alias_is_usable(v):
            return
        seen_low.add(low)
        terms.append(v)

    if meta:
        # Short headline forms + explicit aliases first so the small query
        # budget searches what press headlines actually write before full legal
        # names.
        for v in (meta.get("aliases_en") or []):
            add(v, explicit_alias=True)
        variants = list(_latin_name_variants(meta.get("name_en") or ""))
        for v in reversed(variants):
            add(v, derived=True)
        add(meta.get("name_en"))
        for v in (meta.get("subsidiaries_other") or []):
            add(v)
        for v in (meta.get("keywords") or []):
            add(v, derived=True)
    return terms[:6]


# Words too generic to identify a company on their own when used as a stem
# ("China" from China Automotive Systems, "Up" from Up Fintech).
GENERIC_NAME_WORDS = {
    "china", "chinese", "global", "new", "the", "up", "group", "holdings",
    "holding", "technology", "technologies", "tech", "systems", "system",
    "financial", "finance", "international", "inc", "ltd", "corp",
    "corporation", "company", "limited", "services", "service", "digital",
}
# A headline carrying one of these is CORPORATE news about whoever it names, so
# a bare brand-stem match is trustworthy.
CORPORATE_CONTEXT_WORDS = (
    "report", "reports", "reported", "announce", "announces", "announced",
    "earnings", "results", "revenue", "profit", "loss", "guidance", "outlook",
    "quarter", "quarterly", "fiscal", "q1", "q2", "q3", "q4", "shares", "stock",
    # Result verbs: "GM beats expectations" is a company story even though the
    # ticker is a 2-letter word ("beats" alone would not be, but the ticker must
    # also be present for this path to matter).
    "beats", "misses", "tops", "lags", "forecast",
    "ceo", "cfo", "dividend", "buyback", "repurchase", "acquisition", "merger", "ipo",
    "reverse", "split", "ratio", "ads", "adr", "sec", "filing", "6-k", "13g", "13d",
    "nasdaq", "nyse", "hkex", "privatization", "delist", "delisted", "compliance",
    "regulator", "regulatory", "penalty", "fine", "investigation", "license",
    "delisting", "lawsuit", "partnership", "launch", "expands", "expansion",
    # Analyst vocabulary and the standard market verbs: for a word-like ticker
    # ("KEY upgraded to buy at Citi", "OPEN falls after guidance") these are what
    # separate a story about the company from ordinary English.
    "upgrade", "upgrades", "upgraded", "downgrade", "downgrades", "downgraded",
    "target", "rating", "initiates", "coverage", "overweight", "underweight",
    "outperform", "underperform", "surges", "plunges", "slides", "falls",
    "rises", "jumps", "sinks", "soars", "tumbles", "insider", "shareholder",
    "board", "appoints", "resigns", "hires", "layoffs", "restructuring",
    "bankruptcy", "default", "settlement", "probe", "audit", "sanction",
)


# Words that are common in ordinary English news prose AND are plausible company
# names or tickers. A match on one of these is not evidence that a headline is
# about the company: "Key question for markets", "Five reasons the rally may
# stall", "Markets open higher", "All eyes on the Fed", "Now is the time to buy".
#
# This is a LANGUAGE list, not a news-relevance one - it exists because English
# has words that double as symbols, and it is applied to both the ticker and the
# company-name match. Real brand names of the same length are unaffected
# (Apple, Tesla, Visa, Uber, Meta, Nvidia, Opendoor, LexinFintech), which a
# blanket "short tickers need context" rule would have broken.
PROSE_COLLISION_WORDS = _wordlist("""
open five play love true move live good nice hope blue bell rock gold sand cash
home tech food life time work week year day way own new old big low high free
full best more most only just much many same next last first call plan post
deal star park ship note mail shop room tree wave wind wine wood yard iron jade
leaf mint navy oak palm peak pine rose sage silk snow soil steel stone west
word line page list name case fact test term side sign site size type unit rate
data fund trust group power water light money price value key all now any one
off out top buy sell hold gain lose rise fall drop jump
# Names that are also ordinary words: a bare match needs corporate context
# ("Visa rules for tourists" is not Visa Inc.; "Visa expands settlement" is).
# Kept in the PROSE list (not dropped as an alias): it IS the company's name.
visa delta gap
""")


def _formal_symbol_form(ticker, title_l):
    """
    Does the title use the ticker as a SYMBOL rather than as a word?

    "(OPEN)", "NASDAQ:OPEN", "$KEY", "KEY stock", "OPEN shares", "OPEN - Q3
    results" are symbol usage. A bare "open" in ordinary prose is not, and that
    distinction is what stops word-like tickers from matching every headline.
    """
    t = re.escape(ticker)
    patterns = (
        r"[\(\[]\s*" + t + r"\s*[\)\]]",                 # (OPEN) / [KEY]
        r"(?:nasdaq|nyse|amex|otc|hkex|sehk|lse|tsx)\s*[:\-]\s*" + t + r"(?![a-z0-9])",
        r"\$" + t + r"(?![a-z0-9])",                     # $OPEN
        r"(?<![a-z0-9])" + t + r"\s+[-–—]\s+\S",         # "OPEN - Q3 results"
        r"(?<![a-z0-9])" + t + r"\s+(?:stock|shares?|ads|adr|equity|ticker|"
        r"holdings?|inc|corp|ltd|plc)\b",
    )
    return any(re.search(p, title_l) for p in patterns)


def company_stems(terms):
    """Distinctive first words of multi-word company names, e.g.
    'LexinFintech Holdings' -> 'lexinfintech'. Headlines usually use the brand
    form, so the full legal name alone under-matches."""
    out = set()
    for t in terms or []:
        t = str(t or "").strip()
        if not t or is_chinese(t) or " " not in t:
            continue
        first = t.split()[0].lower()
        if len(first) >= 5 and first not in GENERIC_NAME_WORDS:
            out.add(first)
    return out


def tavily_term_match(title, terms, stems=None):
    """
    Is this headline about the company? A full search term matches by substring;
    a bare brand stem only counts alongside a corporate-context word. That keeps
    'LexinFintech posts Q2 results' (stem + results) while dropping
    'Yuanbao app official download' (stem, no corporate news) and anything that
    merely happens to appear in Tavily's page excerpt.
    """
    if any(_term_in_text(t, title) for t in (terms or [])):
        return True
    if stems is None:
        stems = company_stems(terms)
    if not stems:
        return False
    low = str(title or "").lower()
    if not any(s in low for s in stems):
        return False
    return any(re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", low)
               for w in CORPORATE_CONTEXT_WORDS)


def load_lookup():
    return _read_json(COMPANY_LOOKUP_FILE, {})


def save_lookup(data):
    if NO_WRITE:
        return
    _write_json(COMPANY_LOOKUP_FILE, data)


def prune_unconfigured_lookup(configured, dry_run=False):
    """
    Drop company_lookup.json entries for tickers that left the watchlist.

    The lookup is what every search is built from ("慧择 / 慧择保险 / ..."), so a
    removed holding otherwise lingers in the panel's company lookup and its
    profile keeps being consulted for nothing. Re-adding the ticker simply
    re-discovers it.

    Returns the removed ticker names (sorted). An empty watchlist is a config
    problem, not an instruction to delete the lookup.
    """
    wanted = [t for t in (configured or []) if str(t).strip()]
    if not wanted:
        return []
    try:
        data = load_lookup()
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    stale = sorted(k for k in data if not ticker_is_current(k, wanted))
    if stale and not dry_run:
        for k in stale:
            data.pop(k, None)
        save_lookup(data)
    return stale


def _grounded_names(names, snippets, existing=None):
    """
    Drop AI-extracted names that do not actually occur in the snippets.

    The discovery prompt says "never invent a brand name" and "ONLY include
    names you can support from the search results", but nothing enforced it: a
    hallucinated subsidiary became a live search term, spending the 8-term
    budget on a name that does not exist (and pulling news for whatever it
    resembles). Existing (config-seeded) names are never filtered - they are the
    user's own data.
    """
    hay = re.sub(r"[\s\W_]+", "", " ".join(snippets or []), flags=re.UNICODE).lower()
    keep = {re.sub(r"[\s\W_]+", "", str(x), flags=re.UNICODE).lower()
            for x in (existing or []) if str(x).strip()}
    out = []
    for name in names or []:
        raw = str(name or "").strip()
        if not raw:
            continue
        key = re.sub(r"[\s\W_]+", "", raw, flags=re.UNICODE).lower()
        if key in keep or (key and key in hay):
            out.append(raw)
    return out


def seed_lookup_from_config(config, lookup):
    """
    Merge config_local.json ticker_meta into the lookup (config wins, fills
    gaps). This keeps the knowledge base alive even if the lookup file is
    fresh/deleted, and lets the panel's explicit overrides propagate.
    Returns (lookup, changed).

    ONLY configured tickers are seeded. A watchlist swap leaves the old
    ticker_meta entries in the config (the panel's JSON box is edited by hand),
    and re-seeding them made removed companies compete with the new ones for
    shared brand names - going as far as stripping a live ticker's brand in
    prune_cross_ticker_keywords().
    """
    configured = {str(t).strip().upper()
                  for t in (config.get("tickers") or []) if str(t).strip()}
    meta_map = config.get("ticker_meta", {}) or {}
    list_keys = ("aliases_zh", "aliases_en", "subsidiaries_zh",
                 "subsidiaries_other", "keywords")
    changed = False
    for ticker, meta in meta_map.items():
        if str(ticker).strip().upper() not in configured:
            continue
        meta = meta or {}
        authoritative = bool(meta.get("authoritative"))
        entry = lookup.setdefault(ticker, {})
        for k, v in meta.items():
            if k == "authoritative":
                continue
            if k in list_keys and isinstance(v, list):
                if authoritative:
                    cleaned = list(dict.fromkeys(str(x).strip() for x in v if str(x).strip()))
                    if entry.get(k) != cleaned:
                        entry[k] = cleaned
                        changed = True
                elif v:
                    old = [str(x).strip() for x in (entry.get(k) or []) if str(x).strip()]
                    merged = list(dict.fromkeys(
                        [str(x).strip() for x in v if str(x).strip()] + old))
                    if entry.get(k) != merged:
                        entry[k] = merged
                        changed = True
            elif k == "subsidiary_websites" and isinstance(v, dict):
                if authoritative:
                    if entry.get(k) != v:
                        entry[k] = dict(v)
                        changed = True
                elif v:
                    merged_sw = dict(entry.get(k) or {})
                    merged_sw.update({str(sk): str(sv) for sk, sv in v.items() if sk and sv})
                    if entry.get(k) != merged_sw:
                        entry[k] = merged_sw
                        changed = True
            elif v not in (None, "", [], {}) and entry.get(k) != v:
                entry[k] = v
                changed = True
        if "last_updated" not in entry:
            entry["last_updated"] = datetime.now(EASTERN).strftime("%Y-%m-%d")
            changed = True
    return lookup, changed


def _parse_json_object(content):
    """Best-effort extraction of a JSON object from an AI response."""
    if not content:
        return None
    m = re.search(r"\{.*\}", content, re.DOTALL)
    if not m:
        return None
    try:
        parsed = json.loads(m.group(0))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _as_str_list(val):
    """Normalize a list-or-string JSON field into a list of stripped non-empty strings."""
    if isinstance(val, str):
        s = val.strip()
        return [s] if s else []
    if isinstance(val, (list, tuple, set)):
        return [str(x).strip() for x in val if x is not None and str(x).strip()]
    return []


def _merge_lookup_entry(existing, parsed):
    """Merge AI-extracted discovery data into an existing lookup entry."""
    merged = dict(existing or {})
    for k in ("name_zh", "name_en", "website", "news_url"):
        v = str((parsed or {}).get(k) or "").strip()
        if v:
            merged[k] = v
    for k in ("aliases_zh", "aliases_en", "subsidiaries_zh",
              "subsidiaries_other", "keywords"):
        vals = _as_str_list((parsed or {}).get(k))
        old = _as_str_list(merged.get(k))
        merged[k] = list(dict.fromkeys(old + vals))[:12]
    sw = (parsed or {}).get("subsidiary_websites")
    if isinstance(sw, dict):
        old_sw = merged.get("subsidiary_websites") or {}
        old_sw.update({str(k): str(v) for k, v in sw.items() if k and v})
        merged["subsidiary_websites"] = old_sw
    return merged


def build_site_domains(meta):
    """
    Domains from the profile's websites (official site, news page, subsidiary
    sites) - used for `site:` Google News queries so news posted on the
    company's OWN websites is caught even if no news outlet covers it.
    """
    domains = []
    for key in ("website", "news_url"):
        v = str((meta or {}).get(key) or "").strip()
        if v:
            d = _host_of(v)
            if d and d not in domains:
                domains.append(d)
    for v in ((meta or {}).get("subsidiary_websites") or {}).values():
        v = str(v or "").strip()
        if v:
            d = _host_of(v)
            if d and d not in domains:
                domains.append(d)
    return domains[:3]


def build_discovery_queries(ticker, name_hint, name_en="", overseas_only=False):
    """
    Search queries for subsidiary discovery, built from DIFFERENT ANGLES.

    The old discovery asked one question - "<name> 子公司 旗下品牌" - which
    reliably returns Chinese corporate-registry pages: full legal entity names
    (湖北恒隆汽车系统集团有限公司) and nothing else. That is why discovery never
    surfaced brands (分期乐, 平安普惠, Poni) or overseas entities (Global Care,
    LU Global): registry pages do not list them as brands, and "overseas" is not
    a concept in a domestic registry at all.

    Each angle below targets a different kind of name:
      * operations   - what the businesses/platforms are called
      * brand        - consumer-facing brand names and apps
      * international- foreign subsidiaries, which are the ones that never show
                       up in a Chinese registry search
    """
    name = name_hint or ticker
    if overseas_only:
        return [
            f"{name} overseas subsidiaries international expansion Hong Kong "
            f"Singapore Indonesia Vietnam",
            f"{ticker} {name_en} foreign subsidiary subsidiary list annual report",
            f"{name} 海外 子公司 国际业务 香港 新加坡 越南 印尼",
        ]
    return [
        # Chinese operations + platforms, phrased the way articles phrase them.
        f"{name} 旗下 业务 平台 产品 品牌",
        f"{name} 子公司 品牌 应用",
        # Consumer/brand names, including apps.
        f"{name} 旗下APP 品牌 消费金融 平台 名称",
        # English/brand names and international operations.
        f"{ticker} {name_en} subsidiaries brands international".strip(),
        f"{ticker} {name_en} company structure brands products".strip(),
    ]


# Registry-name suffixes. A name containing one of these is a legal entity, not
# a brand - useful as a classification signal but a poor news search term.
_LEGAL_SUFFIXES = ("有限公司", "股份有限公司", "有限责任公司", "集团有限", "公司",
                   "Inc", "Ltd", "Limited", "LLC", "Corporation", "Co.,")


# Words that make a "keyword" a QUERY PHRASE rather than a name. Discovery
# sometimes returns things like "奇富科技 新闻" or "QFIN 财报" - that is the search
# instruction, not the entity, and as a term it both wastes a budget slot and
# matches nothing.
_QUERY_WORDS = ("新闻", "财报", "公告", "股价", "股票", "业绩", "动态", "消息",
                "news", "stock", "results", "earnings", "report", "quote")
# GENERIC business words. As a search term these match the entire market
# ("金融服务" returned a wall of unrelated finance stories), so a name made only
# of these is never useful - discovery does sometimes emit them.
_GENERIC_TERMS = {
    "金融服务", "金融科技", "fintech", "financial services", "finance",
    "technology", "technology company", "平台", "开放平台", "小微企业金融",
    "小微企业主金融服务", "消费金融", "贷款", "保险", "银行", "投资", "理财",
    "科技", "信息科技", "网络科技", "集团", "控股", "公司", "服务",
}
# A name is generic when every CJK character run in it is one of these words,
# i.e. it carries no company-specific information.
_GENERIC_CJK_RUNS = ("金融", "服务", "科技", "平台", "小微", "企业", "信息",
                     "网络", "集团", "控股", "公司", "消费", "贷款", "银行",
                     "保险", "投资", "理财", "开放")


def is_generic_term(term):
    """True when a term is a generic business phrase, not a company name."""
    t = str(term or "").strip()
    if not t:
        return True
    if t.lower() in _GENERIC_TERMS:
        return True
    if not is_chinese(t):
        return False
    # Strip generic runs; if nothing specific remains, it is generic.
    leftover = t
    for run in _GENERIC_CJK_RUNS:
        leftover = leftover.replace(run, "")
    return len(leftover.strip()) == 0


def brand_like_names(names, limit=8):
    """
    Keep only names that are usable as NEWS SEARCH TERMS.

    Discovery returns far more legal entities than brands, so without this the
    brands are diluted away. Rejected here:
      * legal entities (they contain 有限公司 / Inc / Ltd ...);
      * domains and URLs ("lu.com") - they belong in website fields;
      * query phrases ("奇富科技 新闻", "QFIN 财报") - a phrase with a space or a
        search modifier is the instruction, not a name;
      * mixed-script marketing slogans ("一横N纵") - phrases, not names;
      * anything longer than a brand usually is.
    """
    out = []
    for raw in names or []:
        n = str(raw or "").strip()
        if not n or n in out:
            continue
        if any(suffix in n for suffix in _LEGAL_SUFFIXES):
            continue
        low = n.lower()
        if "http" in low or re.fullmatch(r"[a-z0-9.\-]+\.[a-z]{2,}", low):
            continue                      # a domain, not a name
        # A phrase, not a name: a space inside CHINESE almost always means a
        # query ("奇富科技 新闻"). English brand names legitimately contain
        # spaces ("Poni Insurtech", "Global Care"), so those are allowed.
        if re.search(r"\s", n) and is_chinese(n):
            continue
        if any(w in n for w in _QUERY_WORDS):
            continue
        if is_generic_term(n):
            continue
        # A bare ticker ("CAAS", "LX") is legitimate as an English term - the
        # company's own English name is often exactly that. Keep it.
        if ":" in n and not re.fullmatch(r"[A-Za-z]{1,6}", n):   # "NASDAQ:CAAS"
            continue
        has_cjk = is_chinese(n)
        has_latin = bool(re.search(r"[A-Za-z]", n))
        if has_cjk and has_latin:
            # Allow only when the Latin part is a real word (e.g. "5G网络").
            if not re.findall(r"[A-Za-z]{2,}", n):
                continue
        if has_cjk and not has_latin:
            if not (2 <= len(n) <= 8):
                continue
        elif has_latin and not has_cjk:
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9&.\- ]{1,30}", n):
                continue
            if len(n) > 24:
                continue
        out.append(n)
        if len(out) >= limit:
            break
    return out


def prune_cross_ticker_keywords(lookup, max_tickers=1, active=None):
    """
    A brand name may belong to only ONE ticker in the lookup.

    The brand-discovery pass is fuzzy about ownership: asked for HUIZ's brands,
    the model listed "LU Global" (which is Lufax's). A name attached to several
    tickers makes one company's news look like another's, so it is resolved to
    its most likely owner and removed from the rest.

    Ownership is decided by evidence, not by list order:
      * the name contains the ticker symbol, or starts with / contains the
        ticker's own Chinese or English name -> that ticker keeps it;
      * otherwise it is genuinely ambiguous and is dropped from every ticker
        (the ticker-specific names, which are what actually find news, stay).

    `active` (the configured tickers) excludes entries left behind by a
    previous watchlist: a removed company must not claim a name the current
    portfolio needs, which is exactly what happened after a full swap.

    Deterministic and cheap, so it runs on every discovery.
    """
    def owned_by(ticker, entry, name):
        low = name.lower().strip()
        if len(low) < 2:
            return False
        if re.search(r"(?<![a-z0-9])" + re.escape(ticker.lower()) + r"(?![a-z0-9])", low):
            return True
        is_latin = bool(re.fullmatch(r"[a-z0-9 .&'-]+", low))
        for key in ("name_zh", "name_en"):
            base = str(entry.get(key) or "").strip().lower()
            if len(base) < 2:
                continue
            if is_latin:
                if len(low) < 3 or low in GENERIC_NAME_WORDS:
                    continue
                if (re.search(r"(?<![a-z0-9])" + re.escape(base) + r"(?![a-z0-9])", low)
                        or re.search(r"(?<![a-z0-9])" + re.escape(low) + r"(?![a-z0-9])", base)):
                    return True
            else:
                if base in low or low in base:
                    return True
        return False

    active_set = {str(t).strip().upper() for t in active} if active else None
    owners = {}
    for ticker, entry in (lookup or {}).items():
        if active_set is not None and str(ticker).strip().upper() not in active_set:
            continue
        for k in ("keywords", "subsidiaries_zh", "subsidiaries_other"):
            for name in _as_str_list(entry.get(k)):
                key = name.lower()
                rec = owners.setdefault(key, {"name": name, "where": [], "owners": []})
                rec["where"].append((ticker, k))
                if owned_by(ticker, entry, name) and ticker not in rec["owners"]:
                    rec["owners"].append(ticker)
    resolved = 0
    for key, info in owners.items():
        tickers = {t for t, _ in info["where"]}
        if len(tickers) <= max_tickers:
            continue
        # Only assign ownership when a SINGLE ticker has evidence; if multiple
        # tickers match (ambiguous) or none do, drop everywhere rather than
        # awarding by dict iteration order.
        keep = info["owners"][0] if len(info["owners"]) == 1 else None
        for ticker, field in info["where"]:
            if ticker == keep:
                continue
            entry = lookup.get(ticker) or {}
            entry[field] = [x for x in _as_str_list(entry.get(field))
                            if str(x).strip().lower() != key]
        resolved += 1
    return resolved


def discover_brands(ticker, name_hint, name_en, snippets, config, secrets):
    """
    A second, BRAND-FOCUSED extraction pass over the discovery snippets.

    The main profile extraction returns whatever names it can support, and
    because registry pages dominate the snippets it mostly returns registry
    names. This pass asks a narrower question - "what are the consumer brands,
    products, apps and foreign subsidiaries?" - which is what news headlines
    actually use. Its output is merged into `keywords`, which build_zh_terms()
    now ranks (short brand-like names first), so brands reach the search budget
    even when the registry names are still present.
    """
    if not snippets or not secrets.get("ai_api_key"):
        return []
    base = config.get("ai_base_url") or DEFAULT_AI_BASE
    model = config.get("ai_model") or DEFAULT_AI_MODEL
    prompt = (
        f"From the search results below, list the CONSUMER BRANDS, PRODUCTS, "
        f"APPS and FOREIGN/OVERSEAS subsidiaries of the company {ticker}"
        f"{(' (' + name_hint + ')') if name_hint else ''}.\n"
        f"{('English name: ' + name_en) if name_en else ''}\n"
        "Rules:\n"
        "  - Return the SHORT names that appear in news headlines, NOT legal "
        "entity names. Prefer 分期乐 over 深圳市分期乐网络科技有限公司, and "
        "Fenqile over Shenzhen Fenqile Network Technology Co., Ltd.\n"
        "  - INCLUDE overseas subsidiaries and their local brand names (e.g. "
        "Poni Insurtech, Global Care, LU Global) - these are important and are "
        "easy to miss.\n"
        "  - INCLUDE apps and platform/product names.\n"
        "  - Do NOT include the company's own name, generic words (公司, 集团, "
        "银行 or 'financial services'), domain names or URLs, marketing "
        "slogans, or names you cannot support from the results.\n"
        "  - CRITICAL: every name must belong to THIS company. If a name looks "
        "like it belongs to a DIFFERENT listed company or a competitor, leave "
        "it out.\n"
        'Return ONLY a JSON object: {"brands_zh": [Chinese brand names], '
        '"brands_other": [non-Chinese brand names]}.\n\n'
        "SEARCH RESULTS:\n" + "\n".join(snippets[:14])
    )
    content = _chat(base, model, secrets.get("ai_api_key", ""),
                    "You are a precise JSON-returning assistant.", prompt)
    parsed = _parse_json_object(content) if content else None
    if not parsed:
        return []
    names = []
    for key in ("brands_zh", "brands_other"):
        for v in _as_str_list(parsed.get(key)):
            if v not in names:
                names.append(v)
    grounded = _grounded_names(names, snippets)
    return brand_like_names(grounded)


def discover_identity_from_headlines(ticker, snippets, config, secrets):
    """
    Last-resort identity extraction from NEWS HEADLINES only.

    When the paid discovery sources are unavailable (Tavily's hard daily cap is
    the common case) all we may have is a handful of free news headlines. That
    is still enough to learn the company's Chinese name and common aliases, and
    without them a Chinese-first news search cannot work at all - the ad-hoc
    scan would be left with just the English ticker.

    Returns {name_zh, name_en, aliases_zh} (any of them possibly absent).
    """
    if not snippets or not secrets.get("ai_api_key"):
        return {}
    base = config.get("ai_base_url") or DEFAULT_AI_BASE
    model = config.get("ai_model") or DEFAULT_AI_MODEL
    prompt = (
        f"These are recent news headlines about the stock {ticker}. Identify the "
        "company.\n"
        'Return ONLY a JSON object with keys: name_zh (the company\'s Chinese '
        "name exactly as it appears in Chinese media, or ''), name_en (English "
        "name), aliases_zh (array of other Chinese names/abbreviations used for "
        "it, e.g. 拼多多, 拼多多控股).\n"
        "Only include names you can actually support from the headlines. Use '' "
        "or [] when unsure - never guess.\n\n"
        "HEADLINES:\n" + "\n".join(snippets[:20])
    )
    content = _chat(base, model, secrets.get("ai_api_key", ""),
                    "You are a precise JSON-returning assistant.", prompt)
    parsed = _parse_json_object(content) if content else None
    if not parsed:
        return {}
    out = {}
    for k in ("name_zh", "name_en"):
        v = str(parsed.get(k) or "").strip()
        if v:
            out[k] = v
    aliases = [str(x).strip() for x in (parsed.get("aliases_zh") or []) if str(x).strip()]
    if aliases:
        out["aliases_zh"] = list(dict.fromkeys(aliases))[:6]
    return out


def discover_company(ticker, config, secrets, existing=None, persist=True):
    """
    THE lookup step: for a ticker that is missing / stale / too sparse in
    company_lookup.json, search the web for its Chinese/local names AND its
    brands and overseas entities, extract a structured profile with AI, and
    WRITE IT BACK to the lookup file so it is used from then on.

    Discovery runs TWO passes over DIFFERENT query angles, because one query
    angle returns one kind of name:

      pass 1 - operations (Chinese): 子公司 业务 平台 品牌 -> the company's
               Chinese names plus registry entities.
      pass 2 - international (mixed): overseas/international + annual-report
               phrasing -> the foreign subsidiaries and local brands that a
               Chinese registry search can never surface (Poni Insurtech,
               Global Care, LU Global, Fenmoli...).

    Sources, cheapest first: EXA (semantic, best for related entities) then
    Tavily (reference lookups); free Eastmoney/Google News as a last resort.
    Returns the (possibly minimal) entry.
    """
    existing = existing or {}
    name_hint = str(existing.get("name_zh") or "").strip()
    name_en = str(existing.get("name_en") or "").strip()
    ai_key = secrets.get("ai_api_key", "")
    snippets = []

    def add_snippets(res, label):
        if not res:
            return
        snippets.extend(f"- {it['title']}: {it.get('snippet', '')[:200]}" for it in res)
        print(f"  [discovery] {ticker}: {label} returned {len(res)} result(s).")

    # ---- pass 1: the company's Chinese names, businesses and platforms ----
    queries = build_discovery_queries(ticker, name_hint, name_en)[:3]
    if secrets.get("exa_api_key"):
        # EXA is neural: it finds RELATED entities that keyword search misses.
        q = f"{name_hint or ticker} 子公司 旗下品牌 业务 平台 海外 subsidiaries brands"
        add_snippets(fetch_exa(q, secrets, config, since_dt=None, limit=6,
                               with_text=True, category="company"),
                     "EXA (company)")
    # DeepSeek Search: its Chinese index surfaces the company's OWN site pages
    # ("业务与产品", "集团简介") that the registry-heavy Tavily queries miss -
    # measured on 乐信, where lexin.com/business was the first result.
    if deepseek_enabled(secrets, config):
        add_snippets(fetch_deepseek_search(
            deepseek_discovery_query(name_hint, name_en, ticker), secrets, config,
            since_dt=None, limit=8), "DeepSeek Search")
    if secrets.get("tavily_api_key"):
        for q in queries:
            add_snippets(fetch_tavily(q, secrets, config, since_dt=None, limit=6,
                                      topic="general"), f"Tavily '{q[:34]}'")
            if len(snippets) >= 12:
                break

    # ---- pass 2: overseas / international entities ----
    # This is the angle that finds the subsidiaries a registry search cannot.
    if len(snippets) < 14:
        for q in build_discovery_queries(ticker, name_hint, name_en,
                                        overseas_only=True)[:2]:
            if secrets.get("exa_api_key") and len(snippets) < 8:
                add_snippets(fetch_exa(q, secrets, config, since_dt=None, limit=5,
                                       with_text=True, category="company"),
                             "EXA (overseas)")
            if deepseek_enabled(secrets, config) and len(snippets) < 12:
                add_snippets(fetch_deepseek_search(
                    deepseek_discovery_query(name_hint, name_en, ticker,
                                             overseas=True),
                    secrets, config, since_dt=None, limit=6),
                    "DeepSeek Search (overseas)")
            if secrets.get("tavily_api_key"):
                add_snippets(fetch_tavily(q, secrets, config, since_dt=None, limit=6,
                                          topic="general"), f"Tavily '{q[:34]}'")
            if len(snippets) >= 20:
                break

    # ---- free fallbacks (no paid keys, or everything failed) ----
    # These matter for the AD-HOC scan especially: Tavily has a hard daily cap,
    # and once it is reached discovery would otherwise produce NO profile at all
    # (no Chinese name, no brands), leaving the scan with only the English
    # ticker. Google News is free and still returns plenty.
    name_seed = name_hint or name_en or ticker
    if not snippets:
        em_terms = [ticker] + ([name_hint] if name_hint else [ticker + " 股票"])
        em = fetch_eastmoney_search(ticker, since_dt=None, limit=6, terms=em_terms)
        if em:
            snippets.extend(f"- {it['title']}" for it in em)
    if not snippets:
        # zh feed first (best chance of the Chinese name), then EN for brands.
        for seed_lang in (("zh", name_seed), ("en", name_en or ticker)):
            lang, seed = seed_lang
            gz = fetch_rss(google_news_url(f"{seed} 股票" if lang == "zh" else
                                           f"{seed} stock", lang),
                           ticker, source=f"GoogleNews{'ZH' if lang == 'zh' else ''}",
                           lang=lang)
            if gz:
                snippets.extend(f"- {it['title']}" for it in gz[:8])
                print(f"  [discovery] {ticker}: free {lang.upper()} news fallback "
                      f"returned {len(gz)} headline(s).")

    today = datetime.now(EASTERN).strftime("%Y-%m-%d")
    entry = {
        "name_zh": name_hint,
        "name_en": str(existing.get("name_en") or "").strip(),
        "aliases_zh": list(existing.get("aliases_zh", []) or []),
        "aliases_en": list(existing.get("aliases_en", []) or []),
        "subsidiaries_zh": list(existing.get("subsidiaries_zh", []) or []),
        "subsidiaries_other": list(existing.get("subsidiaries_other", []) or []),
        "keywords": list(existing.get("keywords", []) or []),
        # Carry discovered websites forward! On the 30-day re-discovery the
        # AI's new result set often won't re-emit the company URL - without
        # this, a refresh would silently delete the websites and the
        # GoogleNewsSite (site:) source would go dark for that ticker.
        "website": str(existing.get("website") or "").strip(),
        "news_url": str(existing.get("news_url") or "").strip(),
        "subsidiary_websites": dict(existing.get("subsidiary_websites") or {}),
        "last_updated": today,
        "lookup_attempted": True,
    }

    if ai_key and snippets:
        base = config.get("ai_base_url") or DEFAULT_AI_BASE
        model = config.get("ai_model") or DEFAULT_AI_MODEL
        prompt = (
            f"You are a corporate research assistant. Below are search results "
            f"for the stock {ticker}"
            f"{(' (Chinese name: ' + name_hint + ')') if name_hint else ''}.\n"
            "Extract a structured profile of this company.\n"
            "\n"
            "THE MOST IMPORTANT DISTINCTION - two very different kinds of name:\n"
            "  * BRAND names are short and are what news headlines use:\n"
            "      分期乐, 桔子理财, 提钱乐, 平安普惠, 元保数科, Fenqile, Poni,\n"
            "      Global Care, LU Global\n"
            "  * LEGAL ENTITY names are long, end in 有限公司 / Inc / Ltd, and are\n"
            "    almost never written in a headline:\n"
            "      深圳市分期乐网络科技有限公司, Ping An Puhui Financing Guarantee Co., Ltd.\n"
            "Report BOTH, but never let the legal entities crowd out the brands,\n"
            "and never invent a brand name to fill the list.\n"
            "\n"
            "Keys:\n"
            "  name_zh: official Chinese name (or '' if unknown)\n"
            "  name_en: official English name\n"
            "  aliases_zh: other Chinese names/abbreviations the company is called\n"
            "    (e.g. 乐信集团, 乐信金融)\n"
            "  aliases_en: other ENGLISH names/abbreviations headlines use - the\n"
            "    short form of the legal name (Toyota for Toyota Motor Corporation,\n"
            "    LVMH for LVMH Moet Hennessy Louis Vuitton, Disney for The Walt\n"
            "    Disney Company). This is what makes English coverage work.\n"
            "  subsidiaries_zh: Chinese subsidiary names. List the SHORT BRAND\n"
            "    names FIRST (分期乐, 桔子理财, 提钱乐, 平安普惠, 鼎盛资产, 云犀科技),\n"
            "    then the legal entities. Include platforms, apps, microlending\n"
            "    units, guarantee companies and any Hong Kong entity\n"
            "  subsidiaries_other: non-Chinese subsidiary/brand names - this is\n"
            "    where OVERSEAS entities belong (Fenqile, Poni Insurtech,\n"
            "    Global Care, LU Global, Fenmoli, and any Indonesia/Vietnam/\n"
            "    Singapore/Hong Kong entity). Look for these especially: they are\n"
            "    easy to miss and they never appear in a Chinese registry\n"
            "  website: the official corporate website URL (or '' if unknown)\n"
            "  news_url: the official news / press-release page URL (or '' if unknown)\n"
            "  subsidiary_websites: JSON object mapping each subsidiary/brand\n"
            "    name to its website URL when visible in the results (or {})\n"
            "  keywords: 5-10 search keywords for finding news about this company\n"
            "    AND its subsidiaries. PREFER SHORT BRAND NAMES (Chinese and\n"
            "    English) over legal entity names - these are used as search\n"
            "    terms and long legal names waste the budget\n"
            "ONLY include names and URLs you can support from the search results "
            "below. If something is unclear, omit it rather than guessing.\n"
            "Return ONLY a JSON object with exactly these keys.\n\n"
            "SEARCH RESULTS:\n" + "\n".join(snippets[:16])
        )
        content = _chat(base, model, ai_key, "You are a precise JSON-returning assistant.", prompt)
        parsed = _parse_json_object(content) if content else None
        if parsed:
            # Anti-hallucination: keep only names the snippets actually support.
            for k in ("aliases_zh", "aliases_en", "subsidiaries_zh",
                      "subsidiaries_other", "keywords"):
                before = _as_str_list(parsed.get(k))
                if not before:
                    continue
                grounded = _grounded_names(before, snippets, existing.get(k))
                dropped = len(before) - len(grounded)
                if dropped:
                    print(f"  [discovery] {ticker}: dropped {dropped} {k} name(s) "
                          f"not present in the search results "
                          f"({[x for x in before if x not in grounded][:4]}).")
                parsed[k] = grounded
            entry = _merge_lookup_entry(entry, parsed)
            print(f"  [discovery] {ticker}: extracted profile "
                  f"(zh={entry.get('name_zh') or '?'}, "
                  f"site={entry.get('website') or '?'}, "
                  f"subs_zh={entry.get('subsidiaries_zh')}, "
                  f"subs_other={entry.get('subsidiaries_other')})")
            # Read the company's OWN website before the brand pass. The Search
            # API surfaces those pages; their text is where brands and
            # subsidiaries are actually listed. One Fetch call per discovery -
            # discovery runs monthly per ticker, so this is negligible.
            website = str(entry.get("website") or "").strip()
            if website and deepseek_enabled(secrets, config):
                page = fetch_deepseek_page(website, secrets, config)
                if page:
                    # INSERT at the front: discover_brands() reads snippets[:14],
                    # and by now the list is usually already full, so appending
                    # would put the company's own words exactly where the model
                    # never looks.
                    snippets.insert(0, f"- OFFICIAL SITE {website}: {page[:1500]}")
                    print(f"  [discovery] {ticker}: read the official site "
                          f"({len(page)} chars) for brand extraction.")
            # Second, brand-focused pass: the profile pass above is dominated by
            # registry pages, so brands and overseas brands need their own
            # question. The result goes into `keywords`, which build_zh_terms()
            # ranks (short brand-like names first) so they reach the search
            # budget even alongside the legal names.
            try:
                brands = discover_brands(ticker, name_hint or entry.get("name_zh", ""),
                                         name_en or entry.get("name_en", ""),
                                         snippets, config, secrets)
                if brands:
                    have = set(str(x) for x in (entry.get("keywords") or []))
                    added = [b for b in brands if b not in have]
                    if added:
                        entry["keywords"] = list(entry.get("keywords") or []) + added
                        print(f"  [discovery] {ticker}: brand pass added "
                              f"{len(added)} brand/overseas name(s): {added}")
            except Exception as exc:
                print(f"  [warn] brand extraction failed for {ticker}: {exc}",
                      file=sys.stderr)
        else:
            print(f"  [discovery] {ticker}: AI extraction failed - keeping minimal profile.", file=sys.stderr)
    else:
        print(f"  [discovery] {ticker}: no AI key or no search results - "
              f"keeping minimal profile (will retry when stale).", file=sys.stderr)

    # If discovery produced nothing usable (AI refused to guess, Tavily down,
    # or the daily cap was reached), try the headlines-only identity pass
    # before giving up: a Chinese name is the minimum needed to search the
    # Chinese sources at all.
    if not entry.get("name_zh") and snippets and ai_key:
        try:
            identity = discover_identity_from_headlines(ticker, snippets, config, secrets)
            if identity:
                for k, v in identity.items():
                    if k == "aliases_zh":
                        entry[k] = list(dict.fromkeys(list(entry.get(k) or []) + v))
                    elif v and not entry.get(k):
                        entry[k] = v
                print(f"  [discovery] {ticker}: recovered identity from headlines "
                      f"(zh={entry.get('name_zh') or '?'}, aliases={entry.get('aliases_zh')})")
        except Exception as exc:
            print(f"  [warn] headline identity pass failed for {ticker}: {exc}",
                  file=sys.stderr)

    # If discovery produced nothing usable (AI refused to guess, Tavily down),
    # backdate last_updated so we retry within ~a week instead of waiting out
    # the full refresh window - otherwise a new ticker could sit with zero
    # Chinese-source coverage for 30 days.
    if not entry.get("name_zh") and not (entry.get("subsidiaries_zh") or entry.get("subsidiaries_other")):
        refresh_days = _cfg_int(config, "lookup_refresh_days", LOOKUP_REFRESH_DAYS)
        now_et = datetime.now(EASTERN)
        backdated = now_et - timedelta(days=max(1, refresh_days - 7))
        next_try = backdated + timedelta(days=refresh_days)
        entry["last_updated"] = backdated.strftime("%Y-%m-%d")
        print(f"  [discovery] {ticker}: nothing usable found - will retry lookup "
              f"on {next_try.strftime('%Y-%m-%d')}.")

    # New-subsidiary-discovered alert: when discovery found names the lookup
    # did not have, tell the user on Telegram - this is the "wait, they own
    # Temu / a bank in Hong Kong?" moment, and it is exactly the alpha they
    # want to know about.
    #
    # Skipped entirely for an AD-HOC scan (persist=False): that path must not
    # notify, must not write, and must leave no trace.
    existing_subs = set((existing.get("subsidiaries_zh") or [])
                        + (existing.get("subsidiaries_other") or []))
    new_subs = [s for s in (entry.get("subsidiaries_zh") or [])
                + (entry.get("subsidiaries_other") or []) if s not in existing_subs]
    new_name = bool(entry.get("name_zh")) and entry.get("name_zh") != name_hint
    if persist and (new_subs or new_name) and not NO_WRITE:
        token = secrets.get("telegram_bot_token", "")
        chat_id = secrets.get("telegram_chat_id", "")
        if token and chat_id:
            msg = [f"🧩 New company info discovered for {ticker}"]
            if new_name:
                msg.append(f"Chinese name: {entry['name_zh']}"
                           + (f" ({entry.get('name_en')})" if entry.get("name_en") else ""))
            if new_subs:
                msg.append("New subsidiaries: " + ", ".join(new_subs))
            msg.append("News searches will now cover these. Fix in the panel (Step 3) if wrong.")
            send_telegram(token, chat_id, "\n".join(msg))
            print(f"  [discovery] {ticker}: sent Telegram alert "
                  f"({len(new_subs)} new subsidiary name(s)).")

    if not persist:
        # Ad-hoc scan: return the profile WITHOUT writing company_lookup.json.
        entry["_adhoc"] = True
        return entry

    # Persist to the lookup file (create it if missing).
    lookup = load_lookup()
    lookup[ticker] = entry
    # A brand may belong to only ONE ticker: the brand pass is fuzzy about
    # ownership (asked for HUIZ's brands it once listed "LU Global", which is
    # Lufax's), so names claimed by several tickers are dropped from all of
    # them. Without this, one company's news looks like another's.
    ambiguous = prune_cross_ticker_keywords(
        lookup, active=[t for t in (config.get("tickers") or []) if str(t).strip()])
    if ambiguous:
        print(f"  [discovery] dropped {ambiguous} name(s) claimed by more than one "
              f"ticker (ambiguous ownership).")
    save_lookup(lookup)
    return lookup.get(ticker, entry)


def ensure_company_meta(ticker, config, secrets, force=False, persist=True,
                        allow_discovery=True):
    """
    The per-startup entry point: look the ticker up in company_lookup.json
    (seeded from config ticker_meta), run discovery when it is missing,
    stale, too sparse (no subsidiaries known), or force=True (--rediscover),
    then return the effective profile (discovered entry overlaid with
    explicit config overrides).

    persist=False is the AD-HOC path: it resolves the profile and returns it
    without writing company_lookup.json, so a one-off ticker leaves no trace.
    """
    lookup = load_lookup()
    lookup, seed_changed = seed_lookup_from_config(config, lookup)
    if seed_changed and persist:
        # Persist config-seeded entries so the file exists even for tickers
        # that don't need (re-)discovery (e.g. LX already has subsidiaries).
        save_lookup(lookup)

    entry = lookup.get(ticker)
    today = datetime.now(EASTERN).strftime("%Y-%m-%d")
    refresh_days = _cfg_int(config, "lookup_refresh_days", LOOKUP_REFRESH_DAYS)

    needs_discovery = force or entry is None
    if entry is not None:
        attempted = entry.get("lookup_attempted")
        sparse = not (entry.get("subsidiaries_zh") or entry.get("subsidiaries_other"))
        stale = False
        lu = str(entry.get("last_updated") or "")
        if lu:
            try:
                # Compare date-only to avoid naive/aware datetime mismatches
                # (a TypeError here used to silently mark every entry stale).
                lu_dt = datetime.strptime(lu, "%Y-%m-%d").date()
                cutoff_date = (datetime.now(EASTERN) - timedelta(days=refresh_days)).date()
                stale = lu_dt < cutoff_date
            except Exception:
                stale = True
        # Discover when: stale, or sparse AND never attempted. A seeded entry
        # that already has subsidiaries (from config ticker_meta) is complete
        # enough - no need to burn a search + AI call re-discovering it. A
        # sparse entry that WAS attempted stays until it goes stale, so we
        # don't burn Tavily credits re-searching every single run.
        if not force and (stale or (sparse and not attempted)):
            needs_discovery = True

    if needs_discovery and not allow_discovery:
        # Read-only introspection (--dump-effective-meta, used by the panel's
        # Configuration tab): resolve what is KNOWN without spending EXA/Tavily
        # credits or AI calls on discovery. Discovery belongs behind the explicit
        # "Re-discover subsidiaries" action.
        needs_discovery = False
        print(f"  [lookup] {ticker}: read-only mode - using the stored profile "
              f"(no discovery, no credits).")

    if needs_discovery:
        print(f"  [lookup] {ticker}: {'FORCED ' if force else ''}"
              f"not in company lookup "
              f"{'(or stale/sparse)' if entry else ''} - searching and populating...")
        entry = discover_company(ticker, config, secrets, existing=entry or {},
                                 persist=persist)
    elif entry is not None:
        print(f"  [lookup] {ticker}: from lookup "
              f"({entry.get('name_zh') or '?'}"
              f"{' + ' + str(len(entry.get('subsidiaries_zh') or []) + len(entry.get('subsidiaries_other') or [])) + ' subsidiary term(s)' if entry.get('subsidiaries_zh') or entry.get('subsidiaries_other') else ''})")

    # Explicit config ticker_meta overrides the discovered entry.
    #
    # Scalar fields (name_zh, name_en, website...) are replaced outright, which
    # is what "override" should mean. LIST fields are UNIONED by default,
    # because replacing them silently discards everything discovery had found:
    # a config entry with `subsidiaries_zh: []` would otherwise throw away the
    # 8 CAAS entities the lookup had discovered.
    #
    # `authoritative: true` (set by the panel's names editor) flips that: the
    # panel shows the EFFECTIVE list, so what the user leaves in the box is the
    # whole truth and removing a wrong auto-discovered alias actually removes
    # it. Without this the editor could only ever add.
    cfg_meta = (config.get("ticker_meta") or {}).get(ticker) or {}
    merged = dict(entry or {})
    list_keys = ("aliases_zh", "aliases_en", "subsidiaries_zh",
                 "subsidiaries_other", "keywords")
    authoritative = bool(cfg_meta.get("authoritative"))
    for k, v in cfg_meta.items():
        if k == "authoritative":
            continue
        if k in list_keys and isinstance(v, list):
            cleaned = [str(x).strip() for x in v if str(x).strip()]
            if authoritative:
                merged[k] = list(dict.fromkeys(cleaned))
            else:
                old = [str(x).strip() for x in (merged.get(k) or [])
                       if str(x).strip()]
                merged[k] = list(dict.fromkeys(cleaned + old))
        elif authoritative:
            if v is not None:
                merged[k] = v
        elif v not in (None, "", [], {}):
            merged[k] = v
    return merged


# ---------------------------------------------------------------------------
# SEC EDGAR (via edgartools)
# ---------------------------------------------------------------------------
# Form types that matter to an investor. Includes the company's own reports
# AND ownership filings. Note: US-listed Chinese ADRs are FOREIGN PRIVATE
# ISSUERS - they file 6-K (all material events) and 20-F (annual), NOT 8-K
# or 10-K, and they are exempt from Section 16, so Form 4 (insider trades)
# never appears for them; form "3" (new insider initial ownership) does.
SEC_FORMS = [
    "8-K", "8-K/A", "10-Q", "10-K", "6-K", "6-K/A", "20-F", "F-1", "424B3",
    "424B4", "DEF 14A", "3", "4", "144",
    "SCHEDULE 13D", "SC 13D", "SCHEDULE 13D/A", "SC 13D/A",
    "SCHEDULE 13G", "SC 13G", "SCHEDULE 13G/A", "SC 13G/A",
    "SC 13E-3", "SC 13E-4", "25", "13F-HR",
]


def _extract_sec_substance(form, text):
    """
    Best-effort extraction of WHAT a filing is about from its primary
    document text. Returns (title_suffix, snippet); ('', '') when nothing
    useful is found (caller keeps the plain "form filed date" title).

      - 6-K (the workhorse for Chinese ADRs): the "INFORMATION CONTAINED IN
        THIS REPORT ON FORM 6-K" paragraph (e.g. "...issued a press release
        announcing financial results...").
      - 8-K / 8-K/A (US companies): the Item codes (Item 1.01, 5.02, ...).
      - Form 4 / Form 3 (US companies): insider name + buy/sell + shares.
    """
    if not text:
        return "", ""
    flat = re.sub(r"\s+", " ", text)
    if form in ("6-K", "6-K/A"):
        m = re.search(r"INFORMATION CONTAINED IN THIS REPORT ON FORM 6-K\s*(.+)",
                      flat, re.IGNORECASE)
        para = (m.group(1).strip() if m else "")
        if len(para) < 20:
            return "", ""
        first_sent = re.split(r"(?<=[.!?])\s+", para)[0].strip()
        return first_sent[:130], para[:300]
    if form in ("8-K", "8-K/A"):
        found = []
        for it in re.findall(r"Item\s+(\d\.\d{2}(?:\([a-z]\))?)", flat, re.IGNORECASE):
            code = it.strip()
            if code not in found:
                found.append(code)
        if found:
            return "Item " + ", ".join(found[:6]), "Items: " + ", ".join(found[:8])
        return "", ""
    if form in ("4", "3"):
        m_name = re.search(r"rptOwnerName[^>]*>\s*([^<]+)", flat, re.IGNORECASE)
        name = m_name.group(1).strip() if m_name else ""
        if form == "4":
            code = re.search(r"transactionCode[^>]*>\s*([A-Z])", flat, re.IGNORECASE)
            code = code.group(1).upper() if code else ""
            shares = re.search(r"transactionShares[^>]*>.*?<value>\s*([\d,.]+)",
                               flat, re.IGNORECASE)
            sh = shares.group(1).strip() if shares else ""
            label = {"P": "BOUGHT", "S": "SOLD"}.get(code, code or "")
            parts = [p for p in (name, label, (sh + " sh" if sh else "")) if p]
            return ("Form 4: " + " ".join(parts)) if parts else "", ""
        return (f"Form 3: {name}") if name else "", ""
    return "", ""


def fetch_sec_exhibit_text(filing_url, max_chars=3000, timeout=20):
    """
    Press-release text (EX-99.x) from a filing folder, via the folder's
    index.json. Returns '' when there is nothing usable.

    The SEC requires a descriptive User-Agent; edgartools is NOT used here on
    purpose, so this keeps working even when its local cache is unavailable
    (which is also a silent failure mode of the primary-document path).
    """
    if not filing_url:
        return ""
    base = filing_url.rstrip("/")
    # Callers pass either the filing FOLDER or an …-index.htm page (EDGAR's
    # browse-edgar links point at the index page), so drop a trailing document
    # name before asking for the folder's index.json.
    if base.lower().endswith((".htm", ".html", ".txt")):
        base = base.rsplit("/", 1)[0]
    try:
        resp = requests.get(base + "/index.json",
                            headers={"User-Agent": SEC_USER_AGENT}, timeout=timeout)
        resp.raise_for_status()
        items = ((resp.json() or {}).get("directory") or {}).get("item") or []
    except Exception:
        return ""
    names = [str(it.get("name") or "") for it in items]

    def _usable(n):
        low = n.lower()
        return low.endswith((".htm", ".html", ".txt"))

    # Prefer the press-release exhibit, then any HTML document that is not the
    # index, XBRL R-file, or raw full-submission accession .txt (which starts
    # with any 10-digit CIK like 0001193125-26-123456.txt and contains SGML headers).
    picks = [n for n in names if _usable(n) and re.search(r"ex[-_]?99", n, re.I)]
    if not picks:
        picks = [n for n in names if n.lower().endswith((".htm", ".html"))
                 and not re.search(r"(?:^|[-_])(?:index|r\d+)|^\d{10}-\d{2}-\d{6}", n, re.I)]
    for name in picks[:2]:
        try:
            doc = requests.get(f"{base}/{name}",
                               headers={"User-Agent": SEC_USER_AGENT}, timeout=timeout)
            doc.raise_for_status()
            text = re.sub(r"\s+", " ", strip_tags(doc.text)).strip()
            text = re.sub(
                r"^(?:EX-\d+(?:\.\d+)?\s+\d+\s+\S+\.htm\s*)?"
                r"(?:EXHIBIT\s+\d+(?:\.\d+)?\s*){1,3}",
                "", text, flags=re.IGNORECASE).strip()
        except Exception:
            continue
        # A cover page is short; the press release is not.
        if len(text) > 200:
            return text[:max_chars]
    return ""


_SEC_TICKER_CIK_CACHE = None


def _sec_ticker_to_cik(ticker):
    """Resolve a US ticker symbol to a 10-digit SEC CIK using SEC's official map."""
    global _SEC_TICKER_CIK_CACHE
    sym = str(ticker or "").strip().upper()
    if not sym:
        return ""
    if _SEC_TICKER_CIK_CACHE is None:
        resp = requests.get(
            "https://www.sec.gov/files/company_tickers.json",
            headers={"User-Agent": SEC_USER_AGENT},
            timeout=20,
        )
        resp.raise_for_status()
        raw = resp.json() or {}
        cmap = {}
        for row in raw.values():
            tk = str(row.get("ticker") or "").strip().upper()
            cik_str = str(row.get("cik_str") or "").strip()
            if tk and cik_str:
                cmap[tk] = cik_str.zfill(10)
        _SEC_TICKER_CIK_CACHE = cmap
    return _SEC_TICKER_CIK_CACHE.get(sym, "") or _SEC_TICKER_CIK_CACHE.get(sym.replace(".", "-"), "")


def _fetch_sec_filings_json(ticker, since_dt, conn=None):
    """
    Fetch SEC filings directly from SEC's official JSON submissions API
    (`data.sec.gov/submissions/CIK{cik}.json`).

    Why this beats date-only edgartools:
      * gives exact to-the-second `acceptanceDateTime` (UTC -> ET), eliminating
        the noon-ET bug that silently dropped after-hours 6-Ks / 13Gs / 13Ds;
      * works with plain `requests` even when `edgartools` is not installed;
      * enriches 6-K / 8-K filings with Exhibit 99.x press-release text.
    """
    cik10 = _sec_ticker_to_cik(ticker)
    if not cik10:
        return []
    resp = requests.get(
        f"https://data.sec.gov/submissions/CIK{cik10}.json",
        headers={"User-Agent": SEC_USER_AGENT},
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json() or {}
    company_name = str(data.get("name") or ticker).strip()
    cik_num = str(int(cik10))
    recent = (data.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    dates = recent.get("filingDate") or []
    acc_times = recent.get("acceptanceDateTime") or []
    accs = recent.get("accessionNumber") or []
    prim_docs = recent.get("primaryDocument") or []
    allowed = set(SEC_FORMS)
    since_day = since_dt.astimezone(EASTERN).strftime("%Y-%m-%d") if since_dt else ""
    items = []
    for i, form in enumerate(forms):
        if form not in allowed:
            continue
        filed = str(dates[i] if i < len(dates) else "")
        acc_dt = str(acc_times[i] if i < len(acc_times) else "")
        # Exact acceptanceDateTime (UTC -> ET) when present; else calendar filingDate.
        pub_raw = acc_dt or filed
        pub_dt = _parse_pub(pub_raw)
        if since_dt is not None:
            if pub_dt is not None:
                if _pub_before_since(pub_raw, pub_dt, since_dt):
                    continue
            elif filed and since_day and filed < since_day:
                continue
        acc = str(accs[i] if i < len(accs) else "").strip()
        url = (f"https://www.sec.gov/Archives/edgar/data/{cik_num}/"
               f"{acc.replace('-', '')}/") if acc else ""
        title = f"{company_name} - {form} filed {filed}"
        snippet = ""
        already_seen = (conn is not None
                        and not is_new(conn, ticker, "SEC",
                                       acc or f"{form}-{filed}", title))
        if form in ("6-K", "6-K/A", "8-K", "8-K/A") and url and not already_seen:
            try:
                exhibit = fetch_sec_exhibit_text(url)
                if not exhibit and i < len(prim_docs) and prim_docs[i]:
                    doc = requests.get(f"{url}{prim_docs[i]}",
                                       headers={"User-Agent": SEC_USER_AGENT},
                                       timeout=15)
                    if doc.ok:
                        suffix, snippet = _extract_sec_substance(
                            form, strip_tags(doc.text))
                        if suffix:
                            title = f"{company_name} - {form}: {suffix}"
                if exhibit:
                    snippet = exhibit[:300]
                    title = f"{company_name} - {form}: {exhibit[:130]}"
            except Exception as exc:
                print(f"  [warn] SEC {ticker} {form} enrichment failed: {exc}",
                      file=sys.stderr)
        date_et = (pub_dt.astimezone(EASTERN).strftime("%Y-%m-%d %H:%M:%S")
                   if (pub_dt and acc_dt) else filed)
        items.append({
            "source": "SEC",
            "ticker": ticker,
            "id": acc or f"{form}-{filed}",
            "title": title,
            "url": url,
            "date": date_et,
            "lang": "en",
            "snippet": snippet,
            "form": form,
            "company": company_name,
        })
    return items


def fetch_sec_filings(ticker, since_dt, conn=None):
    """
    SEC filings for this ticker filed since since_dt.

    Uses SEC's official submissions JSON API first (exact acceptanceDateTime,
    no noon-ET after-hours loss, works without edgartools), falling back to
    edgartools if the JSON request fails.

    Returns a list of items, or None if the fetch FAILED (so the caller knows
    NOT to advance the delta timestamp and risk missing news).
    """
    try:
        return _fetch_sec_filings_json(ticker, since_dt, conn=conn)
    except Exception as json_exc:
        if not SEC_AVAILABLE:
            print(f"  [error] SEC {ticker}: {json_exc}", file=sys.stderr)
            return None
        print(f"  [warn] SEC JSON {ticker} failed ({json_exc}); trying edgartools...",
              file=sys.stderr)
    items = []
    try:
        set_identity(SEC_IDENTITY)
        company = Company(ticker)
        filings = company.get_filings(form=SEC_FORMS)
        since_str = since_dt.strftime("%Y-%m-%d") if since_dt is not None else ""
        cik = str(getattr(company, "cik", "") or "").strip()
        for f in filings:
            filed = str(getattr(f, "filing_date", "") or "")
            if filed and since_str and filed < since_str:
                continue
            form = getattr(f, "form", "") or ""
            company_name = getattr(f, "company", "") or ticker
            acc = str(getattr(f, "accession_no", "") or "").strip()
            if acc and cik:
                url = (f"https://www.sec.gov/Archives/edgar/data/{cik}/"
                       f"{acc.replace('-', '')}/")
            else:
                url = ""
            title = f"{company_name} - {form} filed {filed}"
            snippet = ""
            already_seen = (conn is not None
                            and not is_new(conn, ticker, "SEC",
                                           acc or f"{form}-{filed}", title))
            if form in ("6-K", "6-K/A", "8-K", "8-K/A", "4", "3") and not already_seen:
                try:
                    text = f.text()
                    suffix, snippet = _extract_sec_substance(form, text)
                    if not snippet and form in ("6-K", "6-K/A", "8-K", "8-K/A") and url:
                        exhibit = fetch_sec_exhibit_text(url)
                        if exhibit:
                            snippet = exhibit[:300]
                            suffix = exhibit[:130]
                    if suffix:
                        title = f"{company_name} - {form}: {suffix}"
                except Exception as exc:
                    print(f"  [warn] SEC {ticker} {form} enrichment failed: {exc}",
                          file=sys.stderr)
            items.append({
                "source": "SEC",
                "ticker": ticker,
                "id": acc or f"{form}-{filed}",
                "title": title,
                "url": url,
                "date": filed,
                "lang": "en",
                "snippet": snippet,
                "form": form,
                "company": company_name,
            })
    except Exception as exc:
        print(f"  [error] SEC {ticker}: {exc}", file=sys.stderr)
        return None
    return items


# ---------------------------------------------------------------------------
# HKEX Official Filings (dual-listed Chinese ADRs + HK stocks: 03660, 06623...)
# ---------------------------------------------------------------------------
# HKEX's titleSearchServlet requires the internal numeric `stockId`, NOT the
# 5-digit stock code - that is why passing "00700" directly returned 0 rows.
# Resolving code/name via `prefix.do` first yields the real `stockId`, giving
# clean, real-time Inside Information, Earnings Dates, Buyback disclosures
# (Next Day Disclosure Returns) and Connected Transactions hours before US open.
HKEX_PREFIX_API = "https://www1.hkexnews.hk/search/prefix.do"
HKEX_SEARCH_API = "https://www1.hkexnews.hk/search/titleSearchServlet.do"
HKEX_ROUTINE_RE = re.compile(
    r"(?:證券變動月報表|证券变动月报表|monthly return of equity issuer|"
    r"公司資料表|company information sheet|list of directors and their role)",
    re.IGNORECASE,
)
_HKEX_STOCKID_CACHE = {}
# Built-in HK listing codes for major dual-listed Chinese fintech ADRs so HKEX
# works out of the box even before the user edits ticker_meta.hk_code.
KNOWN_HK_CODES = {
    "QFIN": "03660",
    "LU": "06623",
    "BABA": "09988",
    "JD": "09618",
    "BIDU": "09888",
    "NTES": "09999",
    "NIO": "09866",
    "XPEV": "09868",
    "LI": "02015",
    "TME": "01698",
    "BILI": "09626",
    "ZTO": "02057",
    "YUMC": "09987",
    "TCOM": "09961",
    "HTHT": "01179",
    "WB": "09898",
    "BZ": "02076",
    "BEKE": "02423",
    "MNSO": "09896",
    "GDS": "09698",
    "ZLAB": "09688",
    "BGNE": "06160",
}


def resolve_hkex_stock(hk_code="", ticker="", name_zh="", raise_on_error=False):
    """Resolve an HKEX 5-digit code (e.g. '03660') to (stockId, code, name)."""
    code = re.sub(r"\D", "", str(hk_code or ""))
    if not code and ticker:
        tk = str(ticker).strip().upper()
        if tk.endswith(".HK"):
            code = re.sub(r"\D", "", tk[:-3]).zfill(5)
        elif tk in KNOWN_HK_CODES:
            code = KNOWN_HK_CODES[tk]
    if code:
        code = code.zfill(5)[:5]
    query = code or str(name_zh or "").strip()
    if not query:
        return None
    if query in _HKEX_STOCKID_CACHE:
        return _HKEX_STOCKID_CACHE[query]
    try:
        resp = requests.get(
            HKEX_PREFIX_API,
            params={"callback": "cb", "lang": "ZH", "type": "A",
                    "name": query, "market": "SEHK"},
            headers={**WIRE_HEADERS,
                     "Referer": "https://www1.hkexnews.hk/search/titlesearch.xhtml?lang=zh"},
            timeout=15,
        )
        resp.raise_for_status()
        txt = resp.text.strip()
        lpar, rpar = txt.find("("), txt.rfind(")")
        if lpar < 0 or rpar <= lpar:
            raise ValueError("unexpected HKEX prefix.do response format")
        data = json.loads(txt[lpar + 1:rpar])
        infos = data.get("stockInfo") or []
        pick = None
        for info in infos:
            c = str(info.get("code") or "").zfill(5)
            if code and c == code:
                pick = info
                break
        # Never fall back to infos[0] when an explicit HK code failed to match:
        # prefix.do returns unrelated prefix-matching stocks/warrants.
        if pick is None and not code and len(infos) == 1:
            pick = infos[0]
        if not pick or not pick.get("stockId"):
            _HKEX_STOCKID_CACHE[query] = None
            return None
        res = (str(pick["stockId"]), str(pick.get("code") or code).zfill(5),
               str(pick.get("name") or "").strip())
        _HKEX_STOCKID_CACHE[query] = res
        return res
    except Exception as exc:
        print(f"  [warn] HKEX stock lookup '{query}' failed: {exc}", file=sys.stderr)
        if raise_on_error:
            raise
        return None


def fetch_hkex_filings(ticker, since_dt=None, hk_code="", name_zh="", limit=20):
    """
    Official HKEXnews filings for a dual-listed ADR (e.g. QFIN 03660, LU 06623)
    or HK stock. Returns a list of items, [] when not HK-listed, or None on
    network/API failure.
    """
    try:
        resolved = resolve_hkex_stock(hk_code=hk_code, ticker=ticker,
                                      name_zh=name_zh, raise_on_error=True)
    except Exception:
        return None
    if not resolved:
        return []
    stock_id, code, sname = resolved
    now_hk = datetime.now(BEIJING)
    from_dt = (since_dt.astimezone(BEIJING) - timedelta(days=1)
               if since_dt else now_hk - timedelta(days=14))
    try:
        resp = requests.get(
            HKEX_SEARCH_API,
            params={
                "sortDir": "0", "sortByOptions": "DateTime", "category": "0",
                "market": "SEHK", "stockId": stock_id, "documentType": "-1",
                "fromDate": from_dt.strftime("%Y%m%d"),
                "toDate": (now_hk + timedelta(days=1)).strftime("%Y%m%d"),
                "title": "", "searchType": "0",
                "t1code": "-2", "t2Gcode": "-2", "t2code": "-2",
                "rowRange": str(limit), "lang": "ZH",
            },
            headers={**WIRE_HEADERS,
                     "Referer": "https://www1.hkexnews.hk/search/titlesearch.xhtml?lang=zh"},
            timeout=20,
        )
        resp.raise_for_status()
        payload = resp.json() or {}
        # HKEX returns {"result": "null"} when 0 filings match the window.
        rows = json.loads(payload.get("result") or "[]") or []
        if not isinstance(rows, list):
            rows = []
    except Exception as exc:
        print(f"  [error] HKEX {ticker} ({code}): {exc}", file=sys.stderr)
        return None
    items = []
    for row in rows:
        raw_title = strip_tags(str(row.get("TITLE") or "")).strip()
        if not raw_title or HKEX_ROUTINE_RE.search(raw_title):
            continue
        link = str(row.get("FILE_LINK") or "").strip()
        url = (f"https://www1.hkexnews.hk{link}"
               if link.startswith("/") else link)
        # DATE_TIME is "DD/MM/YYYY HH:MM" in Hong Kong (UTC+8, same as BEIJING).
        dt_str = str(row.get("DATE_TIME") or "").strip()
        date_et = ""
        try:
            dt_hk = datetime.strptime(dt_str, "%d/%m/%Y %H:%M").replace(tzinfo=BEIJING)
            date_et = dt_hk.astimezone(EASTERN).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            date_et = _date_from_url(url)
        pub_dt = _parse_pub(date_et)
        if _pub_before_since(date_et, pub_dt, since_dt):
            continue
        short_cat = strip_tags(str(row.get("SHORT_TEXT") or "")).strip()
        prefix = f"{sname} ({code}.HK)" if sname else f"{code}.HK"
        title = f"{prefix}: {raw_title}"
        items.append({
            "source": "HKEX",
            "ticker": ticker,
            "id": str(row.get("NEWS_ID") or url or title),
            "title": title,
            "url": url,
            "date": date_et,
            "lang": "zh" if is_chinese(title) else "en",
            "snippet": short_cat[:300],
        })
    return items


# ---------------------------------------------------------------------------
# Ticker-scoped English primary RSS feeds (Yahoo Finance + Seeking Alpha)
# ---------------------------------------------------------------------------
def fetch_yahoo_rss(ticker, since_dt=None):
    """Yahoo Finance per-ticker headline RSS (PR wires, earnings, Nasdaq notices)."""
    sym = str(ticker or "").strip().upper()
    if not sym:
        return []
    url = (f"https://feeds.finance.yahoo.com/rss/2.0/headline"
           f"?s={urllib.parse.quote_plus(sym)}&region=US&lang=en-US")
    return fetch_rss(url, sym, since_dt, source="YahooFinance", lang="en")


def fetch_seeking_alpha_rss(ticker, since_dt=None):
    """Seeking Alpha per-ticker combined RSS (breaking flashes, earnings, transcripts)."""
    sym = str(ticker or "").strip().upper()
    if not sym or not US_SYMBOL_RE.match(sym):
        return []
    url = f"https://seekingalpha.com/api/sa/combined/{urllib.parse.quote_plus(sym)}.xml"
    return fetch_rss(url, sym, since_dt, source="SeekingAlpha", lang="en")


SEC_VALIDATE_FILE = os.path.join(BASE_DIR, "sec_validate.json")


def sec_validate_due():
    """Run the (informational) SEC coverage check at most once a week -
    it costs one EDGAR request per ticker, which adds up at 15 tickers."""
    data = _read_json(SEC_VALIDATE_FILE, {})
    last = str(data.get("last") or "")
    if not last:
        return True
    try:
        return (datetime.strptime(last, "%Y-%m-%d").date()
                < (datetime.now(EASTERN) - timedelta(days=7)).date())
    except Exception:
        return True


def validate_sec_tickers(tickers):
    """Log which tickers resolve in SEC EDGAR (non-fatal)."""
    if not SEC_AVAILABLE:
        print("  [warn] edgartools not installed - skipping SEC coverage check.")
        return set()
    resolved = set()
    unresolved = []
    # Only US-style symbols: EDGAR has nothing for 0700.HK / 7203.T / MC.PA, and
    # asking anyway burned a request and printed a "could not resolve" error for
    # every non-US ticker, once a week, forever.
    checkable = [t for t in tickers if US_SYMBOL_RE.match(t or "")]
    try:
        set_identity(SEC_IDENTITY)
        for ticker in checkable:
            try:
                company = Company(ticker)
                cik = str(getattr(company, "cik", "") or "").strip()
                name = str(getattr(company, "name", "") or ticker)
                if cik:
                    resolved.add(ticker)
                    print(f"  [sec] {ticker}: OK (CIK {cik}, {name})")
                else:
                    unresolved.append(ticker)
            except Exception as exc:
                unresolved.append(ticker)
                print(f"  [sec] {ticker}: could not resolve in SEC EDGAR ({exc})",
                      file=sys.stderr)
    except Exception as exc:
        print(f"  [warn] SEC coverage check failed: {exc}", file=sys.stderr)
        return resolved
    if unresolved:
        print(f"  [sec] No SEC coverage for: {', '.join(unresolved)} "
              f"(these tickers will only get news feeds).")
    return resolved


# ---------------------------------------------------------------------------
# RSS / Google News (via feedparser)
# ---------------------------------------------------------------------------
_GOOGLE_COOLDOWN_UNTIL = 0.0


def fetch_rss(url, ticker, since_dt=None, source="RSS", lang="en"):
    """
    Fetch + parse an RSS/Atom feed. Uses requests (with a timeout!) instead of
    feedparser's own fetch, because feedparser silently returns an empty feed
    on network errors (which used to advance the delta and permanently skip
    that window) and has no timeout (a hung host stalled the whole cron run).

    Returns a list of items, or None on a hard failure (request error,
    non-200, or an unparseable body). A 200 response that is a legitimately
    empty feed returns [] (delta advances - that is really "no news").
    """
    global _GOOGLE_COOLDOWN_UNTIL
    items = []
    is_google = "news.google.com" in url
    # Rate-limit breaker. Google throttles datacenter IPs: measured 2026-11-16
    # to 11-23, 41 x HTTP 429 and 21 source failures in six days, because one run
    # now asks for 3 Chinese names x 2 editions + 1 English query per ticker.
    # Hammering it again immediately only deepens the block, so a 429 pauses the
    # Google feeds for the rest of this run and the delta stays put (the items
    # are retried next run instead of being skipped for ever).
    if is_google:
        if time.time() < _GOOGLE_COOLDOWN_UNTIL:
            return None
        time.sleep(0.8)          # be polite: fewer calls + wider spacing avoids 429s
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        if is_google and resp.status_code == 429:
            time.sleep(2.0)
            resp = requests.get(url, headers=HEADERS, timeout=20)
        if is_google and resp.status_code == 429:
            _GOOGLE_COOLDOWN_UNTIL = time.time() + 600
            print("  [warn] Google News rate-limited this IP (429) - pausing "
                  "Google feeds for this run; the window is retried next run.",
                  file=sys.stderr)
        resp.raise_for_status()
        parsed = feedparser.parse(resp.content)

        def _entry_dt(entry):
            t = entry.get("published_parsed") or entry.get("updated_parsed")
            return datetime(*t[:6], tzinfo=ZoneInfo("UTC")) if t else None

        # NEWEST FIRST, then cap. Google News returns results in RELEVANCE
        # order, and its top entries are regularly years old (measured
        # 2026-10-06: the LX zh feed's first entries reached back to 2024). Taking
        # entries[:30] before sorting therefore threw away the few fresh items
        # and still advanced the delta, so the source looked "quiet" while it was
        # hiding news.
        entries = sorted(
            parsed.entries,
            key=lambda e: _entry_dt(e) or datetime.min.replace(tzinfo=ZoneInfo("UTC")),
            reverse=True)
        for entry in entries[:RSS_MAX_ITEMS]:
            title = entry.get("title", "").strip()
            link = entry.get("link", "") or url
            if not title:
                continue
            # Google News wraps every article in an opaque
            # news.google.com/rss/articles/CBMi... link, but the feed names the
            # ORIGIN outlet in <source url="https://www.reuters.com">. Keeping
            # that domain gives the story layer a real signal for cross-source
            # duplicate detection (the Google link is only an opaque id).
            origin = ""
            src = entry.get("source")
            if isinstance(src, dict):
                origin = str(src.get("href") or "").strip()
            elif src:
                origin = str(getattr(src, "href", "") or "").strip()
            # Normalize the publish time from the parsed struct_time (UTC ->
            # Eastern, 'YYYY-MM-DD HH:MM:SS') so sorting/display work; keep
            # the raw string as a fallback.
            pub_parsed = entry.get("published_parsed") or entry.get("updated_parsed")
            pub = entry.get("published", "") or entry.get("updated", "")
            date = pub
            if pub_parsed:
                pub_dt = datetime(*pub_parsed[:6], tzinfo=ZoneInfo("UTC"))
                date = pub_dt.astimezone(EASTERN).strftime("%Y-%m-%d %H:%M:%S")
                if since_dt is not None and pub_dt < since_dt.astimezone(ZoneInfo("UTC")):
                    continue
            items.append({
                "source": source,
                "ticker": ticker,
                "id": link or title,
                "title": title,
                "url": link,
                "date": date,
                "feed": url,
                # Origin domain (from <source url>), or ''.
                "origin": origin,
                # Detect the language per item (a zh feed can carry EN titles
                # and vice versa); the caller's 'lang' is only a hint.
                "lang": "zh" if is_chinese(title) else "en",
                "snippet": "",
            })
        if not entries and parsed.get("bozo"):
            # 200 OK but the body was not a parseable feed (HTML error page,
            # captcha, redirect page) -> treat as a failure, don't advance.
            print(f"  [warn] RSS {url}: unparseable feed body (bozo).")
            return None
        return items
    except Exception as exc:
        print(f"  [error] RSS {url}: {exc}", file=sys.stderr)
        return None


def google_news_url(query, lang="en", edition=None):
    """Google News RSS URL. For zh we force Chinese results (hl/gl/ceid)."""
    q = urllib.parse.quote_plus(query)
    if lang == "zh":
        hl, gl, ceid = edition or GOOGLE_NEWS_EDITIONS_ZH[0]
        return (f"https://news.google.com/rss/search?q={q}"
                f"&hl={hl}&gl={gl}&ceid={ceid}")
    return f"https://news.google.com/rss/search?q={q}"


def fetch_google_news_zh(query, ticker, since_dt, source="GoogleNewsZH", editions=None):
    """
    Merge the Chinese Google News editions, newest first.

    No single edition is best for every name: measured 2026-10-06 the CN edition
    had nothing fresher than 353 h for 乐信 while the HK edition had 132 h, and
    the CN edition was clearly best for 奇富科技/元保. One extra free request per
    ticker per run buys the freshest of both. Returns None only when EVERY
    edition failed, so a total failure still does not advance the delta.
    """
    out, seen, failed = [], set(), 0
    eds = editions or GOOGLE_NEWS_EDITIONS_ZH
    for ed in eds:
        res = fetch_rss(google_news_url(query, "zh", ed), ticker, since_dt,
                        source=source, lang="zh")
        if res is None:
            failed += 1
            continue
        for it in res:
            key = normalize_title(it.get("title", ""))
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            out.append(it)
    if failed == len(eds):
        return None
    floor = datetime.min.replace(tzinfo=EASTERN)
    out.sort(key=lambda it: _parse_pub(it.get("date", "")) or floor, reverse=True)
    return out


def substack_query_for_ticker(meta, en_terms, ticker):
    """
    Build a strict `site:substack.com` Google News RSS query for one ticker.

    Substack is a major source of deep-dive fundamental research on small-cap
    China ADRs (Yuanbao, Lexin, Lufax, Qfin, CAAS), but naive queries bring
    heavy homonym trash:
      * bare 2-letter tickers ("LX", "LU", "YB") match Super Bowl LX, Roman
        numerals, and unrelated names;
      * bare "Yuanbao" matches Tencent's flagship AI chatbot/search product.

    So this uses full company names only, adds insurance/ticker context for
    Yuanbao, and caps the horizon at 30 days. Returns '' when no safe English
    name is available.
    """
    tk = str(ticker or "").strip().upper()
    name_en = str((meta or {}).get("name_en") or "").strip().strip('"')
    # Collect unambiguous multi-char English names (skip bare 1-2 letter tickers
    # and generic prose words).
    raw_names = list(en_terms or []) + ([name_en] if name_en else [])
    names, seen = [], set()
    for n in raw_names:
        s = str(n or "").strip().strip('"').rstrip(".,")
        sl = s.lower()
        if not s or len(s) <= 2 or sl == tk.lower() or sl in seen:
            continue
        if sl in PROSE_COLLISION_WORDS or is_generic_term(s):
            continue
        seen.add(sl)
        names.append(s)
    if not names:
        return ""
    if tk == "YB" or any("yuanbao" in n.lower() for n in names):
        return 'site:substack.com "Yuanbao" (YB OR insurance OR insurtech OR NASDAQ) when:30d'
    # Prefer shorter crisp brand names (e.g. "Lexin", "Lufax", "Qifu") over
    # full legal titles ("LexinFintech Holdings Ltd").
    names.sort(key=len)
    parts = [f'"{n}"' if " " in n else n for n in names[:3]]
    return f"site:substack.com ({' OR '.join(parts)}) when:30d"


# ---------------------------------------------------------------------------
# Eastmoney (东方财富) - Chinese financial news search API (no key needed)
# ---------------------------------------------------------------------------
def fetch_eastmoney_search(query, since_dt=None, limit=10, terms=None):
    """
    Search Chinese financial news on Eastmoney by keyword (e.g. 分期乐).
    Public JSONP API; returns a list of items, or None on a hard failure.

    'terms' (the Chinese search terms for this ticker) is used as a precision
    filter: results whose title contains none of the terms are dropped, so
    broad keyword matches (e.g. "乐信" inside an unrelated article) never
    reach the AI or the DB.
    """
    if terms is None:
        terms = [query]
    param = {
        "uid": "",
        "keyword": query,
        "type": ["cmsArticleWebOld"],
        "client": "web",
        "clientType": "web",
        "clientVersion": "curr",
        "param": {
            "cmsArticleWebOld": {
                # "title", NOT "default": full-text scope returns articles that
                # merely mention the keyword anywhere in the body, so with the
                # fetcher's own title filter in place the source was effectively
                # dead. Measured 2026-10-06, per ticker: 陆金所 default 10 raw ->
                # 0 usable vs title 10 -> 10; 奇富科技 10 -> 3 vs 10 -> 10;
                # 慧择 10 -> 0 vs 5 -> 4; 分期乐 10 -> 0 vs 1 -> 1.
                "searchScope": "title",
                "sort": "time",          # newest first
                "pageIndex": 1,
                "pageSize": limit,
                "preTag": "",
                "postTag": "",
            }
        },
    }
    try:
        resp = requests.get(
            EASTMONEY_SEARCH_API,
            params={"cb": "cb", "param": json.dumps(param, ensure_ascii=False)},
            headers=HEADERS, timeout=20,
        )
        resp.raise_for_status()
        text = resp.text.strip()
        m = re.match(r"^[^(]*\((.*)\)\s*;?\s*$", text, re.DOTALL)
        try:
            if m:
                data = json.loads(m.group(1))
            else:
                # Some deployments return plain JSON without the JSONP wrapper.
                data = json.loads(text)
        except Exception as exc:
            # A 200 response we can't parse is a fetch failure, NOT "no news":
            # return None so the delta does not advance past this window.
            print(f"  [warn] Eastmoney search '{query}': unparseable body ({exc}).",
                  file=sys.stderr)
            return None
        res_obj = data.get("result") if isinstance(data, dict) else None
        arts = (res_obj.get("cmsArticleWebOld") if isinstance(res_obj, dict) else None) or []
        items = []
        for a in arts:
            title = strip_tags(a.get("title", ""))
            if not title:
                continue
            # Precision filter: the title must really mention one of the
            # ticker's Chinese names/subsidiaries (not a coincidental
            # substring like 元保 inside 元保险 / 美元保证金).
            if not any(_term_in_text(t, title) for t in terms):
                continue
            url = a.get("url", "") or ""
            content = strip_tags(a.get("content", ""))
            # Eastmoney dates are Beijing wall-clock - normalize to ET.
            date = _zh_date_to_et(a.get("date", ""))
            pub_dt = _parse_pub(date)
            if since_dt is not None and pub_dt and pub_dt < since_dt:
                continue
            items.append({
                "source": "Eastmoney",
                "ticker": "",  # filled by caller
                "id": url or title,
                "title": title,
                "url": url,
                "date": date,
                "lang": "zh" if is_chinese(title) else "en",
                "snippet": content[:300],
            })
        return items
    except Exception as exc:
        print(f"  [error] Eastmoney search '{query}': {exc}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# Eastmoney 股吧 (guba) - the per-stock Chinese message board
# ---------------------------------------------------------------------------
# This is where Chinese retail investors actually talk about a name, and it is
# also where the Chinese write-ups of a filing land hours before any English
# article exists. Measured 2026-11-01 on the US boards: usLU carried
# "陆控三季度总营收61.8亿，消金业务新贷同比增长25.2%" and "陆控三季报发布：
# 结构更优，底盘更稳" - the Q3 numbers the English feed only had as a bare 6-K.
#
# The US board (usLU, usQFIN, ...) is server-rendered and embeds a
# `var article_list={"re":[...]}` blob, so no API key and no JS engine is
# needed. The HK boards (06623, 03660) are JavaScript shells, so they are not
# used: for the ADRs the US board is the same discussion anyway (the usLU page
# reports stockbar_code "hk06623" - Eastmoney merges them).
GUBA_BASE = "https://guba.eastmoney.com"
# Board posts are mostly chatter ("最高点的1%？真么可怕吗"). Only two classes may
# enter the pipeline: posts from a news/announcement account (user_nickname like
# "陆控资讯", post_type 1), and posts whose title carries a corporate event word.
# Everything else is opinion noise with no verifiable content.
GUBA_NEWS_ACCOUNT_MARKS = ("资讯", "公告", "研报", "新闻")


def _guba_article_list(html):
    """Extract the `var article_list={...}` records from a guba board page.

    Returns a list of posts (possibly empty on a quiet board), or None when the
    expected `var article_list=` JSON blob is absent or unparseable (layout change).
    """
    at = html.find("var article_list=")
    if at < 0:
        return None
    brace = html.find("{", at)
    if brace < 0:
        return None
    try:
        obj, _end = json.JSONDecoder().raw_decode(html[brace:])
    except Exception:
        return None
    if not isinstance(obj, dict) or "re" not in obj:
        return None
    posts = obj.get("re")
    return posts if isinstance(posts, list) else []


def fetch_guba(ticker, since_dt=None, terms=None, limit=80):
    """
    One Eastmoney 股吧 board for one ticker. Returns items, or None on a hard
    fetch failure (so the delta is not advanced past a window we never read).

    Precision: the board is ticker-scoped, but a post is only kept when it comes
    from a news/announcement account or its title carries a corporate event word,
    and (for the event-word class) it must name one of the ticker's Chinese
    terms. That is what separates "陆控三季度总营收61.8亿" from "明天会涨吗".
    """
    board = f"us{str(ticker or '').strip().upper()}"
    if not re.match(r"^us[A-Z.]{1,8}$", board):
        return []
    url = f"{GUBA_BASE}/list,{board}.html"
    try:
        resp = requests.get(url, headers={**HEADERS, "Referer": GUBA_BASE + "/"},
                            timeout=25)
        resp.raise_for_status()
    except Exception as exc:
        print(f"  [error] Guba '{board}': {exc}", file=sys.stderr)
        return None
    posts = _guba_article_list(resp.text)
    if posts is None:
        # A 200 with no parseable blob is a page change, not "no news": return
        # None so the window is retried instead of being silently skipped.
        print(f"  [warn] Guba '{board}': no article_list in the page "
              f"({len(resp.text)} bytes) - layout changed?", file=sys.stderr)
        return None
    if not posts:
        return []

    floor = datetime.min.replace(tzinfo=EASTERN)
    match_terms = list(terms or [])
    if match_terms:
        seen_t = {str(t).lower() for t in match_terms}
        for p in posts[:10]:
            sb = re.sub(r"[-－][A-Za-z]+$", "", str(p.get("stockbar_name") or "")).strip()
            if sb and len(sb) >= 2 and is_chinese(sb) and sb.lower() not in seen_t:
                match_terms.append(sb)
                seen_t.add(sb.lower())
    out = []
    for p in posts[:limit]:
        title = strip_tags(str(p.get("post_title") or "")).strip()
        if not title:
            continue
        nick = str(p.get("user_nickname") or "")
        is_news = (int(p.get("post_type") or 0) == 1
                   or any(m in nick for m in GUBA_NEWS_ACCOUNT_MARKS))
        # A news/announcement account still posts index roundups ("纳斯达克中国
        # 金龙指数收涨0.59%") and mirrors of every SEC form ("[Amend] Statement
        # of changes in beneficial ownership"), so the COMPANY NAME is required
        # for every post - news account or not. Measured 2026-11-01 that removes
        # ~60% of the board volume and every one of those was symbol noise.
        if match_terms and not any(_term_in_text(t, title) for t in match_terms):
            continue
        if not is_news and not _event_terms_hit(title, DEEPSEEK_CORP_TERMS):
            continue
        date = _zh_date_to_et(str(p.get("post_publish_time") or ""))
        pub_dt = _parse_pub(date)
        if _pub_before_since(date, pub_dt, since_dt):
            continue
        pid = str(p.get("post_id") or "")
        if not pid:
            continue
        clicks = p.get("post_click_count") or 0
        comments = p.get("post_comment_count") or 0
        snippet = f"{nick} · 阅读 {clicks} · 评论 {comments}".strip()
        abstract = strip_tags(str(p.get("post_abstract") or "")).strip()
        if abstract:
            snippet = f"{snippet} · {abstract[:200]}"
        out.append({
            "source": "Guba",
            "ticker": "",
            "id": f"guba:{board}:{pid}",
            "title": title,
            "url": f"{GUBA_BASE}/news,{board},{pid}.html",
            "date": date,
            "lang": "zh" if is_chinese(title) else "en",
            "snippet": snippet[:300],
        })
    out.sort(key=lambda it: _parse_pub(it.get("date", "")) or floor, reverse=True)
    return out


# ---------------------------------------------------------------------------
# Baidu news (best-effort; degrades gracefully)
# ---------------------------------------------------------------------------
def fetch_baidu_news(query, since_dt=None, limit=10, terms=None):
    """
    Baidu news search page (tn=news). HTML is parsed with a regex on the
    news-title blocks. Best-effort source: an unparseable page returns []
    (we still advance the delta), a network failure returns None (we don't).
    Note: Baidu often redirects automated requests to a CAPTCHA page
    (wappass.baidu.com), so expect few or no items from server IPs.
    """
    headers = dict(HEADERS)
    headers["Accept-Language"] = "zh-CN,zh;q=0.9"
    try:
        resp = requests.get(
            BAIDU_NEWS_URL,
            params={"tn": "news", "word": query, "rtt": 1, "bsst": 1, "cl": 2},
            headers=headers, timeout=20,
        )
        resp.raise_for_status()
        items = []
        pattern = re.compile(
            r'<h3[^>]*class="[^"]*news-title[^"]*"[^>]*>.*?'
            r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.DOTALL)
        for m in pattern.finditer(resp.text):
            url = html.unescape(m.group(1)).strip()
            raw_title = strip_tags(m.group(2))
            if not raw_title:
                continue
            if terms and not any(_term_in_text(t, raw_title) for t in terms):
                continue
            # Extract date from card snippet (e.g. 2026年10月30日 / YYYY-MM-DD) or URL.
            tail = resp.text[m.end():m.end() + 600]
            date_str = ""
            dm = re.search(r"(20\d{2})[-年/.](\d{1,2})[-月/.](\d{1,2})", tail)
            if dm:
                date_str = f"{dm.group(1)}-{int(dm.group(2)):02d}-{int(dm.group(3)):02d}"
            if not date_str:
                date_str = _date_from_url(url)
            items.append({
                "source": "Baidu",
                "ticker": "",
                "id": url or raw_title,
                "title": raw_title,
                "url": url,
                "date": date_str,
                "lang": "zh" if is_chinese(raw_title) else "en",
                "snippet": "",
            })
            if len(items) >= limit:
                break
        return items
    except Exception as exc:
        print(f"  [error] Baidu news '{query}': {exc}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# Tavily - agent-grade news search (free plan: 1,000 credits/month)
# ---------------------------------------------------------------------------
def tavily_usage_today():
    """Usage tracker: daily count (resets at midnight ET) + monthly count
    (resets on the 1st). Both caps are enforced so the free 1,000/month
    plan can never be blown through."""
    data = _read_json(TAVILY_USAGE_FILE, {})
    today = datetime.now(EASTERN).strftime("%Y-%m-%d")
    month = today[:7]
    if data.get("date") != today:
        data["date"] = today
        data["count"] = 0
    if data.get("month") != month:
        data["month"] = month
        data["month_count"] = 0
    return data


# ---------------------------------------------------------------------------
# Domain quality gate - junk / content-farm hostnames
# ---------------------------------------------------------------------------
# EXA and Tavily both return SEO content farms: a page that scrapes one real
# financial story, stuffs every company name it can find into the body, and
# publishes it on a disposable domain. The relevance gate CANNOT catch them,
# because the keyword genuinely is present - that is the entire trick. The
# result is the same article arriving tagged for five different tickers, and
# "news" that reads as noise.
#
# Real examples pulled from the live DB (145 of 1214 rows - 12% - were these,
# and several had already been pushed to Telegram):
#     constanta.fmufjl.cyou            jingmen.visualstudio-cn.top
#     tangier.qepzdeoelpuaftzo.top     oakville.1ejcv.icu
#     novara.whatswebap.com            durban.pc-kakaotalk.com.cn
#     meizhou.qrlwh.com                www.fuhuikjjt.cn
# The signature is a machine-generated label (almost no vowels, or a long
# consonant run) on a cheap TLD, frequently prefixed with a random city name.
#
# This is deliberately conservative, because a false positive SILENTLY DELETES
# a real story. Two mechanisms:
#   1. JUNK_TLDS  - free/abused TLDs that legitimate financial outlets do not
#      use. Dropped outright, which also covers domains that do not exist yet.
#      .top/.xyz are in here rather than the suspect tier below: they are
#      spam-dedicated in practice, so requiring a machine-looking label would
#      let a word-label farm like "spam.top" straight through.
#   2. JUNK_TLDS_SUSPECT - TLDs that are spam-heavy but still carry some real
#      sites (.info, .biz, .site). These need corroboration from a
#      machine-generated label before they are dropped.
# .com/.cn/.net junk is handled by JUNK_HOSTS (curated), because a generic
# label heuristic there would misfire on real outlets - `fx168news.com` has a
# 1-in-6 vowel ratio and `stocktitan.net` has a 7-consonant run; both are real.
JUNK_TLDS = frozenset({
    "cyou", "icu", "buzz", "click", "rest", "monster", "sbs", "cfd", "lol",
    "quest", "makeup", "beauty", "gq", "tk", "ml", "cf", "ga", "loan",
    "download", "men", "bid", "date", "review", "stream", "gdn", "racing",
    "party", "accountant", "cricket", "faith", "zip", "mov", "cam", "surf",
    "mom", "dad", "kim", "country", "work", "top", "xyz",
})
JUNK_TLDS_SUSPECT = frozenset({
    "info", "biz", "site", "online", "website", "space", "fun",
    "host", "store", "live", "life", "world", "today", "press", "digital",
    "agency", "solutions", "services", "support", "center", "tools", "zone",
    "club", "vip", "pw", "ws", "su", "name", "mobi", "asia", "bar", "wiki",
})
# Curated second-level domains observed in the wild. Matched as a SUFFIX, so
# every subdomain of a junk SLD is covered.
JUNK_HOSTS = (
    # .top farms kept as explicit evidence as well as a second line of defence
    # (the .top TLD rule already covers them): their labels look like words, so
    # the machine-label heuristic alone would miss them.
    "visualstudio-cn.top", "qepzdeoelpuaftzo.top", "aljmpzskihrj.top",
    "kmwrnzzvcmuyepx.top", "illgiwnysvcv.top", "notepad-im.top",
    "notepadd.top", "dy-qishui.top",
    # .com / .cn / .net junk (the heuristic deliberately does not run on these)
    "whatswebap.com", "baixi.net", "pc-kakaotalk.com.cn", "world-cn.cn",
    "mtsoln.com", "qrlwh.com", "fuhuikjjt.cn", "caifudd.cn", "4ke.cn",
    # Static screener/directory sites and forex-broker SEO mirror farms
    # observed in live P2/P3 archives (Nov 2026).
    "getstockcheck.com", "stockvane.com",
    "maotaikeji.cn", "jinrongkj.cn", "gelikejijt.cn", "zsyhkj.cn",
    "xiamengkeji.cn", "jinfukecj.cn", "wuchihe.cn",
)
# Narrow static-page / price-bot URL paths on otherwise legitimate financial
# hosts. Official Stockstar announcements (/AN20...) are untouched; only the
# daily close-price bot (/RB20...) and static quote/profile tabs are matched.
_JUNK_URL_PATH_RE = re.compile(
    r"(?:finance\.yahoo\.com/quote/[^/]+/(?:profile|holders|key-statistics|financials)(?:/|$|[?#]))|"
    r"(?:futunn\.com/stock/[^/]+/earnings(?:/|$|[?#]))|"
    r"(?:(?:invest|www)\.cnyes\.com/usstock/detail/[^/]+/news(?:/|$|[?#]))|"
    r"(?:smartkarma\.com/entities/[^/]+/announcements(?:/|$|[?#]))|"
    r"(?:stockstar\.com/RB20\d{10,}\.shtml)",
    re.IGNORECASE,
)


def _host_of(url):
    """Bare lowercase hostname of a URL, without a leading 'www.'.

    Uses urllib.parse (imported as a module at the top of this file - a bare
    `urlparse` is NOT in scope, and a bare try/except around it would have
    turned a NameError into "every URL looks clean", silently disabling this
    whole gate).

    A scheme-less string is handled explicitly: urlparse("example.com") parses
    it as a PATH, so .hostname is None. Without the fallback below every
    scheme-less URL - including a bare host passed in by a caller - looked
    clean, which made the purge command find nothing to delete.
    """
    text = (url or "").strip()
    try:
        host = urllib.parse.urlparse(text).hostname or ""
    except ValueError:
        host = ""
    if not host and "://" not in text:
        authority = re.split(r"[/?#]", text, 1)[0]
        authority = authority.rsplit("@", 1)[-1]          # drop user:pass@
        if authority.startswith("["):                      # IPv6 literal
            host = authority.split("]", 1)[0] + "]"
        else:
            host = authority.split(":", 1)[0]              # drop :port
    host = host.lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def _machine_label(label):
    """True when a hostname label looks generated rather than written.

    Loose on purpose - callers only apply it to TLDs that real financial
    outlets do not publish on, where the cost of a false positive is small.
    """
    core = re.sub(r"[^a-z0-9]", "", (label or "").lower())
    if len(core) < 5:
        return False
    letters = [c for c in core if c.isalpha()]
    digits = sum(1 for c in core if c.isdigit())
    if len(letters) < 3:
        return digits >= 3
    vowels = sum(1 for c in letters if c in "aeiou")
    if vowels / len(letters) < 0.3:
        return True
    run = best = 0
    for c in letters:
        if c in "aeiou":
            run = 0
        else:
            run += 1
            best = max(best, run)
    if best >= 4:
        return True
    return digits >= 2


def is_junk_host(url):
    """True when a URL points at a content farm / disposable spam domain."""
    host = _host_of(url)
    if not host or "." not in host:
        return False
    for bad in JUNK_HOSTS:
        if host == bad or host.endswith("." + bad):
            return True
    labels = host.split(".")
    tld = labels[-1]
    if tld in JUNK_TLDS:
        return True
    if tld in JUNK_TLDS_SUSPECT:
        return any(_machine_label(l) for l in labels[:-1])
    return False


def is_junk_url_path(url):
    """True when a URL on a legitimate host is a static quote/profile/screener
    tab or automated close-price bot page rather than a news article."""
    return bool(url and _JUNK_URL_PATH_RE.search(str(url)))


def is_junk_url(url):
    """True when either the domain is a junk host OR the URL path is a static
    quote/screener/price-bot template."""
    return is_junk_host(url) or is_junk_url_path(url)


def fetch_tavily(query, secrets, config, since_dt=None, limit=8, topic="news",
                 terms=None):
    """
    Tavily search (default topic=news for fresh news; topic=general for
    company/lookup research). One "basic" search = 1 credit on the free plan.

    'terms' = the ticker's search terms (zh + en). When given, results whose
    title/snippet mention NONE of them are DROPPED - Tavily can return
    completely unrelated items (Heineken buybacks for LX, random tech news
    for QFIN), and without a precision filter they would be stored + analyzed
    (wasted tokens). Discovery calls pass no terms (it WANTS broad results).

    Budget (configurable):
      - daily cap  tavily_max_daily_searches   (default 15)
      - monthly cap tavily_max_monthly_searches (default 850)
    Both caps are checked BEFORE the call, so the free allowance is never
    blown. Returns a list of items, or None on a hard failure / when a cap is
    reached (None - NOT [] - so the caller does not advance the delta past a
    window we never actually searched).
    """
    key = secrets.get("tavily_api_key", "")
    if not key:
        return []
    # --no-write / --dry-run must not SPEND anything either. The guard used to
    # sit only around the usage counter, so a "safe" test still fired the real
    # request: the credit was consumed while the panel meter stayed at zero,
    # which is the worst of both worlds. Refuse the call outright instead, and
    # return None so the caller does not advance that source's delta.
    if NO_WRITE:
        print("  [tavily] --no-write/--dry-run: skipping the paid search "
              "(no credits used).")
        return None
    daily_cap = _cfg_int(config, "tavily_max_daily_searches", TAVILY_MAX_DAILY_SEARCHES)
    monthly_cap = _cfg_int(config, "tavily_max_monthly_searches", TAVILY_MAX_MONTHLY_SEARCHES)
    usage = tavily_usage_today()
    if usage.get("count", 0) >= daily_cap:
        print(f"  [warn] Tavily daily cap ({daily_cap}) reached - skipping (delta not advanced).")
        return None
    if usage.get("month_count", 0) >= monthly_cap:
        print(f"  [warn] Tavily monthly cap ({monthly_cap}) reached - skipping (delta not advanced).")
        return None
    try:
        payload = {
            "api_key": key,
            "query": query,
            "topic": topic,
            "max_results": limit,
            "search_depth": "basic",
            "include_answer": False,
            "include_raw_content": False,
        }
        if topic == "news":
            days = 1
            if since_dt:
                days = max(1, min(7, (datetime.now(EASTERN) - since_dt).days + 1))
            payload["days"] = days
        resp = requests.post(TAVILY_API, json=payload, timeout=25)
        resp.raise_for_status()
        data = resp.json()
        # Count the credit ONLY after a successful call (and never in
        # --no-write mode, so safe testing doesn't consume the budget).
        if not NO_WRITE:
            usage["count"] += 1
            usage["month_count"] += 1
            _write_json(TAVILY_USAGE_FILE, usage)
        items = []
        junk = 0
        stems = company_stems(terms)
        for r in data.get("results", []) or []:
            title = (r.get("title") or "").strip()
            url = r.get("url", "") or ""
            if not title:
                continue
            if is_junk_url(url):
                junk += 1
                continue
            content = (r.get("content") or "")[:300]
            # Precision filter (news path only): drop results whose TITLE is not
            # about the company. Eastmoney and Baidu already filter on the
            # title; Tavily was the outlier that also matched its page-content
            # excerpt, and that excerpt is noisy page furniture (nav links,
            # sidebars, unrelated tickers) - which is how rows about a
            # completely different company reached the database. The brand-stem
            # fallback in tavily_term_match keeps legitimate headlines that use
            # the short name instead of the full legal one.
            if terms:
                if not tavily_term_match(title, terms, stems):
                    continue
            date = r.get("published_date", "") or ""
            pub_dt = _parse_pub(date)
            if topic == "news" and _pub_before_since(date, pub_dt, since_dt):
                continue
            items.append({
                "source": "Tavily",
                "ticker": "",
                "id": url or title,
                "title": title,
                "url": url,
                "date": date,
                "lang": "zh" if is_chinese(title) else "en",
                "snippet": content,
            })
        if junk:
            print(f"  [tavily] dropped {junk} junk-domain result(s) "
                  f"(content farms / disposable spam hosts).")
        return items
    except Exception as exc:
        print(f"  [error] Tavily search '{query}': {exc}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# China macro watch - the "I HAVE TO KNOW" tier (huge policy/market news)
# ---------------------------------------------------------------------------
# A FREE regex gate decides whether an item is macro-relevant - NO AI cost to
# filter. Only the few items that match ever reach the AI (one tiny batched
# call per run). This is how "huge Chinese news" gets delivered without
# burning tokens on everything else.
MACRO_KEYWORDS = [    # Monetary policy
    r"降息", r"加息", r"降准", r"LPR", r"贷款市场报价利率", r"中期借贷便利|MLF",
    r"逆回购", r"存款准备金", r"货币政策", r"利率下调|下调利率|降低利率",
    # China-policy anchors. These are what let a China headline read as macro:
    # the gate needs a strong anchor or TWO distinct hits (see is_macro), so a
    # US Fed headline that merely contains 加息 no longer qualifies.
    r"央行", r"利率体系", r"六大行|国有大行", r"公开市场操作",
    r"财政部", r"证监会", r"国家发改委|发改委", r"中国人民银行",
    # Fiscal / stimulus
    r"刺激(经济|消费|内需|市场)", r"万亿", r"特别国债", r"专项债",
    r"财政(刺激|政策)", r"扩大内需", r"消费券", r"国常会", r"政治局会议",
    r"中央经济工作会议", r"中央金融工作会议",
    # Fintech / consumer-loan / online-insurance regulation & liquidity
    r"助贷", r"网络小额贷款|网络小贷|互联网小额贷款", r"消费金融(监管|新规|公司|ABS)?",
    r"小额贷款(新规|利率|监管)?", r"个人征信|征信(新规|监管)?",
    r"金融监管总局|银保监会|国家金融监督管理总局", r"互联网金融(监管|整治|新规|协会)?",
    r"互联网贷款(新规|监管)?", r"贷款(新规|年化利率|利率上限)", r"利率上限",
    r"现金贷", r"金融科技(监管|新规)?", r"人工智能(金融|信贷|风控)|AI(金融|贷款|信贷)",
    # Online insurance ("10 Don'ts" / auto-debit / fee caps / health-ins shifts)
    r"互联网保险(监管|新规|十不得|负面清单|整治|规范)?", r"保险中介|保险经纪(监管|新规)?",
    r"报行合一", r"免健告", r"代理退保",
    # Financial "black/gray" debt-evasion / anti-collection crackdown (directly
    # impacts LX/LU/QFIN collection rates and YB fraudulent surrender claims)
    r"金融黑灰产|黑灰产", r"反催收", r"恶意逃废债|逃废债",
    # Consumer-loan ABS, non-bank liquidity & household credit contraction
    r"消费贷ABS|消费金融ABS|助贷ABS", r"住户短期消费贷款|居民消费贷",
    # Auto steering / smart chassis (CAAS industry shifts & national standards)
    r"线控转向", r"智能底盘",
    # Markets / external risk
    r"中概股", r"中国金龙指数", r"熔断", r"千股跌停", r"退市新规",
    r"制裁", r"关税", r"出口管制", r"实体清单",
]
# English labels for the most important patterns (used as a tag in the digest
# and as the fallback when macro_translate is off - zero AI).
MACRO_TAGS = [
    ("降息", "RATE CUT"), ("加息", "RATE HIKE"), ("降准", "RRR CUT"),
    ("LPR", "LPR"), ("特别国债", "T-BOND ISSUE"), ("万亿", "HUGE STIMULUS"),
    ("刺激", "STIMULUS"), ("国常会", "STATE COUNCIL"), ("政治局", "POLITBURO"),
    ("金融黑灰产|黑灰产|反催收|恶意逃废债|逃废债|代理退保", "ANTI-FRAUD CRACKDOWN"),
    ("互联网保险|十不得|报行合一|免健告|水滴筹|水滴公司", "INSURTECH REG"),
    ("消费贷ABS|消费金融ABS|助贷ABS|住户短期消费贷款|居民消费贷", "CREDIT & ABS"),
    ("助贷", "ASSISTED-LOAN REG"), ("消费金融", "CONSUMER-FINANCE REG"),
    ("网络小贷|网络小额贷款|互联网小额贷款", "ONLINE-LENDING REG"),
    ("信也科技|嘉银科技", "FINTECH PEER"),
    ("线控转向|智能底盘", "AUTO CHASSIS"),
    ("催收", "DEBT-COLLECTION"), ("现金贷", "CASH-LOAN REG"),
    ("金融监管总局|银保监会|国家金融监督管理总局", "FIN REGULATOR"),
    ("中概股|中国金龙", "CHINA ADR"), ("关税", "TARIFF"), ("制裁", "SANCTIONS"),
    ("出口管制|实体清单", "EXPORT CONTROL"),
]
# One compact Google News query for longer-form macro coverage (the wires
# carry the flash items; this catches the articles). Uses OR + when:7d because
# space-separated terms are AND-joined by Google News and returned 0 hits.
MACRO_GNEWS_QUERY = "(央行降息 OR 央行降准 OR LPR OR 助贷监管 OR 消费金融监管 OR 互联网保险监管 OR 金融黑灰产 OR 中概股) when:7d"
# Primary regulator sources, reached through the news index because the
# regulators' own listing pages are JavaScript-driven and their item APIs are
# not public (verified 2026-10-06: the NFRA/CSRC list pages return a JS shell,
# their guessed JSON endpoints 404). These queries DO work: site:nfra.gov.cn
# 处罚 returned items ~2.4 days old and site:csrc.gov.cn 处罚 returned actual
# 行政处罚决定书 documents, i.e. the primary penalty text rather than a news
# write-up of it.
REGULATOR_SITE_QUERIES = (
    "site:nfra.gov.cn 处罚",
    "site:csrc.gov.cn 处罚",
    "site:pbc.gov.cn 行政处罚",
)

# ---------------------------------------------------------------------------
# INDUSTRY / THEME watch (the fix for "the 15-lender audit news never arrived")
# ---------------------------------------------------------------------------
# The per-ticker sources all require the COMPANY to be named, so a sector-wide
# regulatory event - "中互金协会：15家助贷平台提交专项审计报告", "互联网保险
# 十不得", "网信办整治反催收黑灰产", "信也科技Q3国内放款腰斩" - is invisible
# to per-ticker feeds: the headlines name the industry or a peer, not 乐信/元保.
# These OR-batched queries (5 total, fewer than the old 6 to stay gentle on
# Google News rate limits) search those THEMES and feed the China-macro tier.
#
# Deliberately narrow: each query pairs a sector/peer noun with a policy,
# liquidity, or material-event word, and admission requires BOTH a sector/peer
# pattern AND an action/material pattern so generic chatter stays out.
SECTOR_REGULATORY_QUERIES = (
    "(助贷 OR 互联网贷款) (专项审计 OR 自律 OR 新规 OR 监管 OR 整改 OR 座谈会) when:14d",
    "(消费金融 OR 小额贷款 OR 融资担保) (监管 OR 处罚 OR 利率上限 OR 清退 OR 牌照) when:14d",
    "(互联网保险 OR 水滴筹 OR 健康险) (十不得 OR 自动扣费 OR 静默续保 OR 负面清单 OR 报行合一 OR 免健告) when:14d",
    "(金融黑灰产 OR 反催收 OR 恶意逃废债 OR 代理退保) (整治 OR 监管 OR 打击 OR 处置) when:14d",
    "(消费贷ABS OR 消费金融ABS OR 住户短期消费贷款 OR 信也科技 OR 嘉银科技 OR 水滴公司) (发行 OR 流动性 OR 萎缩 OR 财报 OR 业绩 OR 扣费 OR 违规) when:14d",
)
# An item must match one of these to count as sector regulation / read-through.
# Kept separate from MACRO_KEYWORDS so queries can be batched while admission
# stays strict.
SECTOR_REGULATORY_PATTERNS = (
    r"助贷", r"互联网贷款", r"网络小贷", r"网络小额贷款", r"小额贷款",
    r"消费金融", r"现金贷", r"贷款中介", r"汽车金融", r"征信", r"催收",
    r"融资担保",
    # Online insurance / insurtech (YB & peers)
    r"互联网保险", r"保险中介", r"保险经纪", r"健康险", r"惠民保", r"水滴筹", r"水滴公司",
    # Financial black/gray debt-evasion & surrender fraud
    r"金融黑灰产", r"黑灰产", r"反催收", r"恶意逃废债", r"逃废债", r"代理退保",
    # Consumer-loan ABS, liquidity & household credit volume
    r"消费贷ABS", r"消费金融ABS", r"助贷ABS", r"住户短期消费贷款", r"居民消费贷",
    # Direct listed fintech peers (FinVolution / Jiayin) for sector read-through
    r"信也科技", r"嘉银科技",
    # Auto smart chassis / steer-by-wire (CAAS standards & industry shifts)
    r"线控转向", r"智能底盘",
    # Bank lending-conduct stories ("多家银行严控贷款违规流向…监管力度进一步
    # 增强") matter to the same lenders, and 贷款 alone would match everything.
    r"贷款违规", r"贷款流向", r"银行.{0,4}贷款", r"助贷机构",
)
# A policy/action/material-event word must ALSO be present: sector nouns alone
# match market chatter ("助贷概念股大涨"), which is not actionable.
SECTOR_ACTION_PATTERNS = (
    r"审计", r"自律", r"新规", r"监管", r"检查", r"处罚", r"罚款", r"约谈",
    r"整改", r"合规", r"通知", r"征求意见", r"利率上限", r"备案", r"清退",
    r"通报", r"整治", r"规范", r"指引", r"办法",
    # Online insurance, symposiums, black-gray crackdowns, ABS/liquidity, peer earnings
    r"十不得", r"负面清单", r"自动扣费", r"静默续保", r"报行合一", r"免健告",
    r"座谈会", r"打击", r"处置", r"发行", r"流动性", r"萎缩", r"缩表", r"净减",
    r"牌照", r"扣费", r"违规", r"财报", r"业绩", r"放款", r"国标", r"强制性标准",
)
# World news that is NOT market-moving for Chinese ADRs, however dramatic. Used
# as a veto on the macro tier: drama scores high with an LLM, and without this a
# missile strike outranks an assist-loan regulation. A strong China POLICY anchor
# always overrides it (制裁/关税 stories legitimately mention both).
WORLD_NOISE_PATTERNS = (
    r"袭击|空袭|导弹|无人机|击落|爆炸|枪击|恐袭|交火|停火|伤亡|死亡|受伤",
    r"飓风|台风|地震|洪水|山火|干旱|海啸|火山",
    r"坠机|相撞|脱轨|沉没|火灾|起火|油轮|事故",
    r"选举|大选|就职|弹劾|辞职|组阁",
    r"军事|军舰|战机|武装|冲突|战争",
    r"球队|联赛|世界杯|奥运|比赛|夺冠",
)


def is_world_noise(text):
    """True for drama/geopolitics/accidents that are not ADR-market news."""
    if not text:
        return False
    return any(re.search(p, text) for p in WORLD_NOISE_PATTERNS)


def is_sector_regulation(text):
    """
    Is this INDUSTRY regulation for the consumer-lending / fintech sector?

    Needs a sector noun AND a policy/action word, so '助贷概念股大涨' or a single
    platform's product launch does not qualify, while '15家助贷平台提交专项审计
    报告' and '互联网贷款自律筹备组将扩容' both do.
    """
    if not text:
        return False
    if not any(re.search(p, text, re.IGNORECASE) for p in SECTOR_REGULATORY_PATTERNS):
        return False
    return any(re.search(p, text, re.IGNORECASE) for p in SECTOR_ACTION_PATTERNS)


def macro_tag(text):
    """English label for a macro item (first matching pattern), or 'MACRO'."""
    for pat, label in MACRO_TAGS:
        if re.search(pat, text, re.IGNORECASE):
            return label
    return "MACRO"


def exa_usage_today():
    """EXA usage tracker: daily count (resets at midnight ET) + monthly count.
    Both caps are enforced so the free ~1,000/month plan is never blown."""
    data = _read_json(EXA_USAGE_FILE, {})
    today = datetime.now(EASTERN).strftime("%Y-%m-%d")
    month = today[:7]
    if data.get("date") != today:
        data["date"] = today
        data["count"] = 0
    if data.get("month") != month:
        data["month"] = month
        data["month_count"] = 0
    return data


def fetch_exa(query, secrets, config, since_dt=None, limit=6, with_text=False,
              category="news"):
    """
    EXA AI neural search. Finds pages ABOUT the concept, not just containing
    the keywords - catches differently-worded big news the regex never sees,
    and related entities during discovery (category="company" finds company
    profile pages, e.g. 深圳市分期乐网络科技 for LX).

    Budget (configurable): daily cap exa_max_daily_searches (default 32),
    monthly cap exa_max_monthly_searches (default 980). Returns a list of
    items, or None on failure / when capped (delta not advanced).
    'with_text' is used only for discovery (small maxCharacters; costs a
    little more, but discovery runs monthly).
    """
    key = secrets.get("exa_api_key", "")
    if not key:
        return []
    # Same as Tavily: a dry run must not spend a credit it does not record.
    if NO_WRITE:
        print("  [exa] --no-write/--dry-run: skipping the paid search "
              "(no credits used).")
        return None
    daily_cap = _cfg_int(config, "exa_max_daily_searches", EXA_MAX_DAILY_SEARCHES)
    monthly_cap = _cfg_int(config, "exa_max_monthly_searches", EXA_MAX_MONTHLY_SEARCHES)
    usage = exa_usage_today()
    if usage.get("count", 0) >= daily_cap:
        print(f"  [warn] EXA daily cap ({daily_cap}) reached - skipping (delta not advanced).")
        return None
    if usage.get("month_count", 0) >= monthly_cap:
        print(f"  [warn] EXA monthly cap ({monthly_cap}) reached - skipping (delta not advanced).")
        return None
    try:
        payload = {"query": query, "numResults": limit, "type": "neural",
                   "category": category}
        if with_text:
            payload["contents"] = {"text": {"maxCharacters": 300}}
        if category == "news" and since_dt is not None:
            payload["startPublishedDate"] = (
                since_dt.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%S.000Z"))
        resp = requests.post(EXA_API,
                             headers={"x-api-key": key, "Content-Type": "application/json"},
                             json=payload, timeout=25)
        resp.raise_for_status()
        data = resp.json()
        # Count the credit ONLY after a successful call (and never in
        # --no-write mode).
        if not NO_WRITE:
            usage["count"] += 1
            usage["month_count"] += 1
            _write_json(EXA_USAGE_FILE, usage)
        # DELTA ENFORCEMENT: startPublishedDate above is only a HINT - EXA's
        # neural search regularly ignores it and serves months-old pages
        # (recycled stories that would then be AI-scored and PUSHED as "new").
        # Verify the returned publishedDate ourselves, like Tavily/the wires:
        #   - dated result older than since_dt -> dropped;
        #   - news-category result with NO parsable date -> also dropped
        #     (its freshness cannot be proven). Discovery/company searches
        #     (category="company") are exempt - profile pages aren't news.
        enforce_delta = category == "news" and since_dt is not None
        items = []
        dropped = 0
        junk = 0
        for r in data.get("results", []) or []:
            title = (r.get("title") or "").strip()
            url = r.get("url") or ""
            if not title:
                continue
            if is_junk_url(url):
                junk += 1
                continue
            if enforce_delta:
                raw_pub = r.get("publishedDate") or ""
                pub_dt = _parse_pub(raw_pub)
                if pub_dt is None or _pub_before_since(raw_pub, pub_dt, since_dt):
                    dropped += 1
                    continue
            items.append({
                "source": "Exa",
                "ticker": "",
                "id": url or title,
                "title": title,
                "url": url,
                "date": r.get("publishedDate") or "",
                "lang": "zh" if is_chinese(title) else "en",
                "snippet": (r.get("text") or "")[:300],
            })
        if dropped:
            print(f"  [exa] dropped {dropped} stale/undated result(s) "
                  f"(delta window starts {since_dt.strftime('%Y-%m-%d %H:%M')}).")
        if junk:
            print(f"  [exa] dropped {junk} junk-domain result(s) "
                  f"(content farms / disposable spam hosts).")
        return items
    except Exception as exc:
        print(f"  [error] EXA search '{query[:50]}': {exc}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# DeepSeek Search / Fetch - the cheap third paid source
# ---------------------------------------------------------------------------
# Why it is here:
#   * it is the only paid source with its OWN Chinese index, so it adds Chinese
#     coverage the free sources miss (official-site pages, trade press);
#   * it costs $0.75 / 1,000 SUCCESSFUL requests and empty results are free,
#     which makes a per-ticker-per-run query affordable (~$0.30/month here);
#   * it is a natural BACKUP: when Tavily or EXA hit their caps it keeps going,
#     and its query operators (lang:/site:/after:) make the intent precise.
def deepseek_key(secrets, config):
    """
    The bearer key for the DeepSeek Search API.

    A dedicated `deepseek_api_key` wins. Otherwise the AI key is reused ONLY
    when it is really a DeepSeek key: provider deepseek with the DeepSeek base
    URL (or no explicit base). A Gemini/OpenAI key, or a proxy key aimed at a
    different host, cannot authenticate against api.deepseek.com.
    """
    key = str((secrets or {}).get("deepseek_api_key") or "").strip()
    if key:
        return key
    provider = str((config or {}).get("ai_provider") or "").strip().lower()
    base = str((config or {}).get("ai_base_url") or "").strip().lower()
    if "api.deepseek.com" in base or (provider == "deepseek" and not base):
        return str((secrets or {}).get("ai_api_key") or "").strip()
    return ""


def deepseek_enabled(secrets, config, source_key="deepseek_search"):
    """Is this DeepSeek source switched on AND usable?"""
    if not (config.get("sources", {}) or {}).get(source_key, True):
        return False
    return bool(deepseek_key(secrets, config))


_CHEAP_CAP_WARNED = False


def deepseek_usage_today():
    """
    DeepSeek usage tracker.

    `count` / `month_count` are BILLABLE requests: a search that returns an
    empty results array is free, so it must not consume budget. `attempts` (all
    calls) and `fetch_count` (Fetch API pages) are informational.
    """
    data = _read_json(DEEPSEEK_USAGE_FILE, {})
    today = datetime.now(EASTERN).strftime("%Y-%m-%d")
    month = today[:7]
    if data.get("date") != today:
        data["date"] = today
        data["count"] = 0
        data["attempts"] = 0
        data["fetch_count"] = 0
    if data.get("month") != month:
        data["month"] = month
        data["month_count"] = 0
    return data


def _deepseek_after(since_dt):
    """
    The `after:` date for a query.

    One day earlier than the exact delta on purpose: the engine's date has only
    day precision, and the exact publish timestamp is re-checked on every
    result, so a wider query loses nothing and misses nothing.
    """
    anchor = since_dt or (datetime.now(EASTERN) - timedelta(days=1))
    return (anchor - timedelta(days=1)).strftime("%Y-%m-%d")


def deepseek_name(meta, zh_terms, en_terms, ticker):
    """The name a headline/search would use: Chinese name, else the short
    derived English form ("Toyota", "Alibaba"), else the ticker."""
    if zh_terms:
        return str(zh_terms[0]).strip()
    variants = _latin_name_variants(str((meta or {}).get("name_en") or ""))
    if variants:
        return variants[-1]
    if en_terms:
        return str(en_terms[0]).strip()
    return ticker


def deepseek_ticker_query(meta, zh_terms, en_terms, ticker, since_dt):
    after = _deepseek_after(since_dt)
    name = deepseek_name(meta, zh_terms, en_terms, ticker)
    if zh_terms:
        q = f"{name} 新闻 after:{after} lang:zh"
    else:
        # "AAPL stock" returned quote pages for days; "<name> news" returned
        # real Apple Intelligence/China coverage.
        q = f"{name} news after:{after}"
    return q[:128]


def deepseek_macro_query(since_dt):
    return (f"中国 助贷 消费金融 互联网保险 黑灰产 反催收 ABS 监管 降准 降息 "
            f"after:{_deepseek_after(since_dt)} lang:zh")[:128]


def deepseek_discovery_query(name_hint, name_en, ticker, overseas=False):
    if overseas:
        name = name_en or name_hint or ticker
        return f"{name} overseas subsidiaries brands acquisitions"[:128]
    if name_hint:
        return f"{name_hint} 子公司 旗下品牌 业务 平台 lang:zh"[:128]
    return f"{name_en or ticker} subsidiaries brands business"[:128]


def _date_from_url(url):
    """
    Pull a filing date out of a URL.

    HKEXnews document URLs carry it (`/2026/0727/2026072700039.pdf`) and so do
    Stockstar announcement ids (`AN2026101600036209`). The API often returns
    `date: null` for PDFs, and without a date the freshness gate would drop
    them.
    """
    text = str(url or "")
    m = re.search(r"/(20\d{2})/(\d{2})(\d{2})/", text)
    if not m:
        # Stockstar: AN2026101600036209 (date + sequence, no separator).
        m = re.search(r"AN(20\d{2})(\d{2})(\d{2})", text)
    if not m:
        m = re.search(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)", text)
    if m and 1 <= int(m.group(2)) <= 12 and 1 <= int(m.group(3)) <= 31:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return ""


# How many article pages a single run may open just to recover a publish date.
# A plain GET per undated-but-relevant find, so it is free, but it must stay
# bounded: a pathological run must not crawl 100 pages.
_PAGE_DATE_BUDGET = 12
_PAGE_DATE_USED = 0
_PAGE_DATE_PATTERNS = (
    r'"datePublished"\s*:\s*"(20\d{2}-\d{2}-\d{2})[T ](\d{1,2}:\d{2}(?::\d{2})?)(Z|[+-]\d{2}:?\d{2})?"',
    r'"publish[_-]?time"\s*:\s*"(20\d{2}-\d{2}-\d{2})[T ](\d{1,2}:\d{2}(?::\d{2})?)(Z|[+-]\d{2}:?\d{2})?"',
    r'property=["\']article:published_time["\']\s+content=["\'](20\d{2}-\d{2}-\d{2})[T ](\d{1,2}:\d{2}(?::\d{2})?)(Z|[+-]\d{2}:?\d{2})?["\']',
    r'(20\d{2}-\d{2}-\d{2})\s+(\d{1,2}:\d{2}(?::\d{2})?)',
    r'(20\d{2})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2}:\d{2}(?::\d{2})?)',
)


def _date_from_page(url, timeout=8):
    """
    Recover the publish date from an article page.

    Why this exists: measured 2026-11-01 across the watchlist, 9 of the 10
    high-value finds that ONLY DeepSeek surfaced were undated ("乐信季报图解",
    "肖文杰狂赚1.1亿分红的另一面", "元保被9000条投诉缠上", "老虎国际首财季经调整
    转蚀2380万美元"), and the freshness gate drops undated items - so the deepest
    Chinese analysis was being thrown away as unverifiable. Opening the page and
    reading its own date is the honest way to keep it.

    Returns an ET-normalized 'YYYY-MM-DD HH:MM:SS' string, or "" when the page
    has no recognisable date or the budget/network stops us.
    """
    global _PAGE_DATE_USED
    if _PAGE_DATE_USED >= _PAGE_DATE_BUDGET:
        return ""
    text = str(url or "")
    if not text.startswith(("http://", "https://")):
        return ""
    _PAGE_DATE_USED += 1
    try:
        resp = requests.get(text, headers=HEADERS, timeout=timeout)
        resp.raise_for_status()
        html = resp.text[:250000]
    except Exception:
        return ""
    for pat in _PAGE_DATE_PATTERNS:
        for m in re.finditer(pat, html):
            g = m.groups()
            tz = ""
            if pat.startswith("(20") and len(g) >= 4:      # 2026年10月30日 9:46
                year, mon, day, hm = g[0], g[1], g[2], g[3]
                tparts = hm.split(":")
                hh = f"{int(tparts[0]):02d}"
                mm = tparts[1]
                ss = tparts[2] if len(tparts) >= 3 else "00"
                stamp = f"{year}-{int(mon):02d}-{int(day):02d} {hh}:{mm}:{ss}"
            elif len(g) >= 2:
                tparts = g[1].split(":")
                hh = f"{int(tparts[0]):02d}"
                mm = tparts[1]
                ss = tparts[2] if len(tparts) >= 3 else "00"
                tz = (g[2] or "") if len(g) >= 3 else ""
                if tz and re.fullmatch(r"[+-]\d{4}", tz):
                    tz = tz[:3] + ":" + tz[3:]
                stamp = f"{g[0]}T{hh}:{mm}:{ss}{tz}" if tz else f"{g[0]} {hh}:{mm}:{ss}"
            else:
                stamp = g[0]
            if tz:
                dt = _parse_pub(stamp)
                if dt is not None:
                    return dt.astimezone(EASTERN).strftime("%Y-%m-%d %H:%M:%S")
            else:
                et = _zh_date_to_et(stamp)
                if et and _parse_pub(et) is not None:
                    return et
    return ""


def deepseek_hk_code(meta, ticker=""):
    """The HK listing code (e.g. 06623 for Lufax), from profile or KNOWN_HK_CODES."""
    code = re.sub(r"\D", "", str((meta or {}).get("hk_code") or ""))
    if not code:
        tk = str(ticker or (meta or {}).get("ticker") or "").strip().upper()
        code = KNOWN_HK_CODES.get(tk, "")
    return code[:5]


def deepseek_corp_query(name, since_dt):
    """
    The corporate-event query: what actually happened to this company.

    The reverse-split vocabulary (合股/并股/拆股/ADS比例变更) stays - it is what
    found the 陆金所 ADS-ratio change - but on its own it is far too narrow: it
    only ever looks for share-count mechanics. The broad event vocabulary below
    covers what actually moves these names (earnings, buybacks, insider sales,
    privatisation, penalties, management changes) at the SAME cost: still one
    paid search per ticker per run.

    Caveat measured 2026-11-01, and the reason the freshness gate stays strict:
    DeepSeek Search returns many undated evergreen pages ("乐信季报图解" from
    June, the 元保 exposé from March, a 2024 CAAS buyback). Rated on title alone
    they look like 9-10/10 alpha, but they are months old. Only dated results
    inside the window may be pushed - an undated "great" find is usually a stale
    one.
    """
    return (f"{name} 财报 业绩 公告 回购 减持 私有化 监管 处罚 高管 "
            f"合股 并股 拆股 ADS比例变更 after:{_deepseek_after(since_dt)}")[:128]


def deepseek_hk_query(code, name, since_dt):
    return f"{code} {name} after:{_deepseek_after(since_dt)}"[:128]


def deepseek_press_query(name, site, since_dt):
    # No lang:/before: here: a single site: plus after: is what worked.
    return f"{name} site:{site} after:{_deepseek_after(since_dt)}"[:128]


def deepseek_press_site(now=None):
    """Rotate the press outlet by day so every paper gets a turn."""
    now = now or datetime.now(EASTERN)
    return DEEPSEEK_PRESS_SITES[now.timetuple().tm_yday % len(DEEPSEEK_PRESS_SITES)]


def _event_terms_hit(hay, terms):
    """
    Does the text contain one of the event words?

    ASCII terms need word boundaries: a bare `ads` must not match "loads", while
    Chinese terms are plain substrings.
    """
    text = str(hay or "").lower()
    for term in terms or []:
        word = str(term).strip().lower()
        if not word:
            continue
        if re.fullmatch(r"[a-z0-9 .\-]+", word):
            if re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])",
                         text):
                return True
        elif word in text:
            return True
    return False


def fetch_deepseek_search(query, secrets, config, since_dt=None, limit=10,
                          terms=None, lang=None, ori_question=None,
                          require_date=None, event_terms=None):
    """
    One DeepSeek Search request.

    Returns a list of items, or None on a hard failure / when a cap is reached
    (None - NOT [] - so the caller does not advance that source's delta past a
    window that was never searched). Empty results return [] (and are free).

    `require_date` defaults to "yes when there is a delta window": an undated
    news hit cannot be proven fresh, so it is dropped rather than risk pushing a
    recycled story. Discovery passes since_dt=None (profile pages are undated).
    """
    global _DEEPSEEK_EXHAUSTED, _CHEAP_CAP_WARNED
    key = deepseek_key(secrets, config)
    if not key:
        return []
    if _DEEPSEEK_EXHAUSTED:
        return None
    if NO_WRITE:
        print("  [deepseek] --no-write/--dry-run: skipping the paid search "
              "(no requests used).")
        return None
    daily_cap = _cfg_int(config, "deepseek_max_daily_searches",
                         DEEPSEEK_MAX_DAILY_SEARCHES)
    monthly_cap = _cfg_int(config, "deepseek_max_monthly_searches",
                           DEEPSEEK_MAX_MONTHLY_SEARCHES)
    usage = deepseek_usage_today()
    if usage.get("count", 0) >= daily_cap:
        if not _CHEAP_CAP_WARNED:
            print(f"  [warn] DeepSeek Search daily cap ({daily_cap}) reached - "
                  f"skipping (delta not advanced).")
            _CHEAP_CAP_WARNED = True
        return None
    if usage.get("month_count", 0) >= monthly_cap:
        if not _CHEAP_CAP_WARNED:
            print(f"  [warn] DeepSeek Search monthly cap ({monthly_cap}) reached - "
                  f"skipping (delta not advanced).")
            _CHEAP_CAP_WARNED = True
        return None
    query = str(query or "").strip()[:128]
    if not query:
        return []
    body = {"query": query, "count": max(1, min(50, int(limit))),
            "need_content": False}
    if ori_question:
        body["ori_question"] = str(ori_question).strip()[:128]
    if require_date is None:
        require_date = since_dt is not None
    try:
        resp = requests.post(
            DEEPSEEK_SEARCH_API,
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json"},
            json=body, timeout=30)
        if resp.status_code == 402:
            _DEEPSEEK_EXHAUSTED = True
            print("  [warn] DeepSeek balance exhausted (HTTP 402) - Search is "
                  "disabled for the rest of this run.", file=sys.stderr)
            return None
        if resp.status_code == 429:
            print("  [warn] DeepSeek Search rate limit (429) - skipping this one.",
                  file=sys.stderr)
            return None
        if resp.status_code >= 400:
            print(f"  [error] DeepSeek Search HTTP {resp.status_code}: "
                  f"{resp.text[:200]}", file=sys.stderr)
            return None
        data = resp.json()
    except Exception as exc:
        print(f"  [error] DeepSeek Search '{query[:44]}': {exc}", file=sys.stderr)
        return None

    if not isinstance(data, dict):
        print(f"  [error] DeepSeek Search '{query[:44]}': unexpected JSON type {type(data).__name__}",
              file=sys.stderr)
        return None
    results = data.get("results") or []
    # Bill only when the API returned a non-empty result list.
    usage["attempts"] = usage.get("attempts", 0) + 1
    if results:
        usage["count"] = usage.get("count", 0) + 1
        usage["month_count"] = usage.get("month_count", 0) + 1
    try:
        _write_json(DEEPSEEK_USAGE_FILE, usage)
    except Exception:
        pass

    items = []
    stems = company_stems(terms)
    dropped = junk = 0
    dropped_event = 0
    for r in results:
        title = str(r.get("title") or "").strip()
        url = str(r.get("url") or "").strip()
        if not title or not url:
            continue
        if is_junk_url(url):
            junk += 1
            continue
        if terms and not tavily_term_match(title, terms, stems):
            continue
        summary = str(r.get("summary") or "").strip()
        if event_terms:
            if not _event_terms_hit(f"{title} {summary}", event_terms):
                dropped_event += 1
                continue
        date = str(r.get("date") or "") or _date_from_url(url)
        pub_dt = _parse_pub(date)
        if pub_dt is None and since_dt is not None:
            # Undated but event-relevant: read the page's own date before the
            # freshness gate throws away the deepest Chinese analysis there is.
            # (This is a free GET, budgeted per run - see _date_from_page.)
            resolved = _date_from_page(url)
            if resolved:
                date = resolved
                pub_dt = _parse_pub(date)
        if since_dt is not None:
            if require_date and pub_dt is None:
                dropped += 1
                continue
            if _pub_before_since(date, pub_dt, since_dt):
                dropped += 1
                continue
        summary = str(r.get("summary") or "").strip()
        snippet = summary or str(r.get("snippet") or "").strip()
        item_lang = lang or ("zh" if (is_chinese(title) or is_chinese(snippet))
                             else "en")
        items.append({
            "source": "DeepSeekSearch",
            "ticker": "",
            "id": url or title,
            "title": title,
            "url": url,
            "date": date,
            "lang": item_lang,
            "snippet": snippet[:400],
            # Kept for the run log / future ranking; the pipeline ignores them.
            "authority": r.get("authority"),
            "rerank_score": r.get("rerank_score"),
        })
    if dropped:
        print(f"  [deepseek] dropped {dropped} stale/undated result(s) "
              f"(delta window starts {since_dt.strftime('%Y-%m-%d %H:%M')}).")
    if junk:
        print(f"  [deepseek] dropped {junk} junk-domain result(s).")
    if dropped_event:
        print(f"  [deepseek] dropped {dropped_event} result(s) with no event "
              f"word (profile/quote pages).")
    return items


def fetch_deepseek_page(url, secrets, config):
    """
    Fetch one page as Markdown through the DeepSeek Fetch API.

    Used by discovery to read the company's OWN website: the Search API already
    surfaces those pages, but their content is what names the brands and
    subsidiaries that a registry search never lists. One call per discovery
    (monthly per ticker), $0.75/1,000 successful fetches.
    """
    global _DEEPSEEK_EXHAUSTED
    key = deepseek_key(secrets, config)
    if not key or _DEEPSEEK_EXHAUSTED or NO_WRITE:
        return ""
    text = str(url or "").strip()
    if not text.lower().startswith(("http://", "https://")):
        return ""
    try:
        parsed = urllib.parse.urlparse(text)
        if not parsed.hostname or parsed.username or parsed.password:
            return ""
        resp = requests.post(
            DEEPSEEK_FETCH_API,
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json"},
            json={"url": text[:8192]}, timeout=40)
        if resp.status_code == 402:
            _DEEPSEEK_EXHAUSTED = True
            print("  [warn] DeepSeek balance exhausted (HTTP 402) - Fetch is "
                  "disabled for the rest of this run.", file=sys.stderr)
            return ""
        if resp.status_code != 200:
            print(f"  [deepseek] fetch HTTP {resp.status_code} for {text[:70]}",
                  file=sys.stderr)
            return ""
        content = str((resp.json() or {}).get("content") or "")
    except Exception as exc:
        print(f"  [deepseek] fetch failed for {text[:70]}: {exc}", file=sys.stderr)
        return ""
    if content:
        usage = deepseek_usage_today()
        usage["fetch_count"] = usage.get("fetch_count", 0) + 1
        try:
            _write_json(DEEPSEEK_USAGE_FILE, usage)
        except Exception:
            pass
    return content


# ---------------------------------------------------------------------------
# Chinese fast-news wires (the real-time "tape" - where alpha breaks first)
# ---------------------------------------------------------------------------
# 东财 7x24 快讯 (Eastmoney) and 新浪 7x24 (Sina): global breaking-news feeds
# in Chinese. Fetched ONCE per run and filtered per ticker by Chinese
# name/subsidiary terms inside the loop (no per-ticker queries, so just one
# request per wire per run). cls.cn now requires signed requests and
# 格隆汇's API is unstable - not worth the fragility.
EASTMONEY_724_API = "https://np-listapi.eastmoney.com/comm/web/getFastNewsList"
SINA_724_API = "https://zhibo.sina.com.cn/api/zhibo/feed"
# How many pages of each wire to walk per run. Measured 2026-10-06: Eastmoney
# pageSize=200 covers ~14 h and Sina page_size=100 covers ~2.5 h, while runs are
# 8-16 h apart - one page each silently discarded most of the tape.
EASTMONEY_WIRE_PAGES = 2
# Sina's page holds ~2.5 h, so covering the 16 h overnight gap needs ~7 pages.
SINA_WIRE_PAGES = 10
# Newest-first cap applied AFTER sorting by date (Google News returns
# relevance-ordered entries whose top items can be years old).
RSS_MAX_ITEMS = 30
# Google News editions merged for the Chinese feed. No single edition is best for
# every name (measured 2026-10-06: CN had nothing fresher than 353 h for 乐信
# while HK had 132 h; CN was much fresher for 奇富科技/元保). Order matters only
# as the default; results are merged and sorted newest-first anyway.
GOOGLE_NEWS_EDITIONS_ZH = (
    ("zh-CN", "CN", "CN:zh-Hans"),
    ("zh-HK", "HK", "HK:zh-Hant"),
)
WIRE_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
}


def fetch_eastmoney_724(limit=200, pages=EASTMONEY_WIRE_PAGES):
    """
    Eastmoney 7x24 breaking-news wire (kuaixun), paginated.

    Returns a list of raw items (ticker/source filled by the caller), or None on
    failure (so no delta is advanced for that wire).

    ONE page was never enough: measured 2026-10-06, pageSize=50 spans 4 h 17 m
    and pageSize=200 spans 14 h 17 m, while the runs are 8-16 h apart - so the
    majority of every window was never even requested, and because the delta
    then advanced, those items could never be recovered. The API paginates
    backwards with the `sortEnd` cursor it returns in `data`.
    """
    items, seen_ids, sort_end = [], set(), ""
    for _ in range(max(1, pages)):
        try:
            resp = requests.get(
                EASTMONEY_724_API,
                params={"client": "web", "biz": "web_724", "fastColumn": "102",
                        "sortEnd": sort_end, "pageSize": str(limit),
                        "req_trace": str(int(time.time() * 1000))},
                headers={**WIRE_HEADERS, "Referer": "https://kuaixun.eastmoney.com/"},
                timeout=20,
            )
            resp.raise_for_status()
            data = resp.json().get("data") or {}
            page = data.get("fastNewsList") or []
        except Exception as exc:
            print(f"  [error] Eastmoney 7x24 wire: {exc}", file=sys.stderr)
            return items if items else None
        if not page:
            break
        for it in page:
            title = strip_tags(it.get("title") or "") or strip_tags(it.get("summary") or "")
            if not title:
                continue
            ident = str(it.get("code") or title)
            if ident in seen_ids:
                continue
            seen_ids.add(ident)
            items.append({
                "source": "",
                "ticker": "",
                "id": ident,
                "title": title,
                # The wire API carries no link, but the item code is the article
                # id on finance.eastmoney.com (verified: HTTP 200), so the digest
                # can link to the source instead of nothing.
                "url": (f"https://finance.eastmoney.com/a/{ident}.html"
                        if ident.isdigit() else (it.get("url") or "")),
                # showTime is Beijing wall-clock - normalize to ET.
                "date": _zh_date_to_et(it.get("showTime") or ""),
                "lang": "zh",
                "snippet": strip_tags(it.get("summary") or "")[:300],
            })
        nxt = str(data.get("sortEnd") or "")
        if not nxt or nxt == sort_end:
            break          # no cursor (or it did not move): this was the last page
        sort_end = nxt
    return items


def fetch_sina_724(limit=100, pages=SINA_WIRE_PAGES):
    """
    Sina 7x24 fast-news wire (财经7x24), paginated backwards.

    One page of 100 spans only ~2.5 h (measured 2026-10-06) against 8-16 h
    between runs, so the page number is walked until a page is empty, a page
    repeats, or the cap is reached. Returns a list of raw items, or None on
    failure (nothing at all retrieved).
    """
    items, seen_ids = [], set()
    for page in range(1, max(1, pages) + 1):
        try:
            resp = requests.get(
                SINA_724_API,
                params={"page": str(page), "page_size": str(limit), "zhibo_id": "152",
                        "tag_id": "0", "dire": "f", "dpc": "1"},
                headers={**WIRE_HEADERS, "Referer": "https://finance.sina.com.cn/7x24/"},
                timeout=20,
            )
            resp.raise_for_status()
            lst = (((resp.json().get("result") or {}).get("data") or {})
                   .get("feed") or {}).get("list") or []
        except Exception as exc:
            print(f"  [error] Sina 7x24 wire (page {page}): {exc}", file=sys.stderr)
            return items if items else None
        fresh = 0
        for it in lst:
            title = strip_tags(it.get("rich_text") or it.get("text") or "")
            if not title:
                continue
            ident = str(it.get("id") or title)
            if ident in seen_ids:
                continue
            seen_ids.add(ident)
            fresh += 1
            items.append({
                "source": "",
                "ticker": "",
                "id": str(it.get("id") or title),
                "title": title[:200],
                # Sina gives a real document URL; the digest used to link nowhere.
                "url": str(it.get("docurl") or "").strip(),
                # create_time is Beijing wall-clock - normalize to ET.
                "date": _zh_date_to_et(it.get("create_time") or ""),
                "lang": "zh",
                "snippet": title[:300],
            })
        if fresh == 0:
            break          # the feed ran out: no need to ask for page N+1
    return items


# ---------------------------------------------------------------------------
# AI helpers
# ---------------------------------------------------------------------------
AI_RETRIES = 2
AI_RETRY_DELAY_SEC = 3


def _is_retryable(resp):
    """Return True if an HTTP response is a transient failure worth retrying."""
    if resp is None:
        return True
    return resp.status_code in (429,) or resp.status_code >= 500


def _chat(base, model, key, system, user, timeout=60, allow_ai=False):
    """One chat completion call with retry for transient failures."""
    # --no-write (and therefore --dry-run) must not SPEND either. Tavily and EXA
    # already refuse, but the AI call did not, so the "free" test command was the
    # most expensive thing in the system - while GUIDE-NEWS.md promised it makes
    # no paid calls. Returning None puts the caller on its fail-closed path,
    # unless a read-only AI preview mode (--dry-run --regroup-events) opts in.
    if NO_WRITE and not allow_ai:
        print("  [ai] --no-write/--dry-run: skipping the AI call (no tokens used).")
        return None
    url = base.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.2,
    }
    last_exc = None
    attempts = 0
    for attempt in range(AI_RETRIES + 1):
        resp = None
        attempts = attempt + 1
        try:
            resp = requests.post(
                url,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json=payload,
                timeout=timeout,
            )
            if not _is_retryable(resp):
                resp.raise_for_status()
                return resp.json()["choices"][0]["message"]["content"]
            last_exc = f"HTTP {resp.status_code}"
        except Exception as exc:
            last_exc = exc
            if isinstance(exc, requests.exceptions.HTTPError) and resp is not None \
                    and resp.status_code in (400, 401, 402, 403, 404, 422):
                break
        if attempt < AI_RETRIES:
            print(f"  [warn] AI call attempt {attempt + 1} failed ({last_exc}); "
                  f"retrying in {AI_RETRY_DELAY_SEC}s...", file=sys.stderr)
            time.sleep(AI_RETRY_DELAY_SEC)
    print(f"  [error] AI call failed after {attempts} attempt(s): {last_exc}",
          file=sys.stderr)
    return None


def _parse_json_array(content):
    """Best-effort extraction of a JSON array from an AI response."""
    if not content:
        return None
    text = str(content)
    decoder = json.JSONDecoder()
    # Prefer fenced ```json ... ``` blocks first when present.
    candidates = [m.group(1) for m in re.finditer(r"```(?:json)?\s*([\s\S]*?)```", text, re.I)]
    candidates.append(text)
    best = None
    for blob in candidates:
        idx = 0
        while True:
            pos = blob.find("[", idx)
            if pos == -1:
                break
            try:
                parsed, _ = decoder.raw_decode(blob, pos)
                if isinstance(parsed, list):
                    # Prefer a non-empty list of dicts if multiple bracketed lists appear.
                    if parsed and all(isinstance(x, dict) for x in parsed):
                        return parsed
                    if best is None or len(parsed) > len(best):
                        best = parsed
            except Exception:
                pass
            idx = pos + 1
        if best is not None:
            return best
    return None


# ---------------------------------------------------------------------------
# AI analysis: one batched call per ticker (translate + summarize + score)
# ---------------------------------------------------------------------------
def ai_analyze(items, config, secrets, meta_map, conn=None, run_start=None,
               prompt_mode=None, prompt_extra=""):
    """
    For each ticker, ONE batched AI call that:
      - translates titles to English,
      - summarizes,
      - categorizes (filing/earnings/press_release/analyst/regulatory/
        ownership/delisting/fraud/other),
      - scores importance 1-10,
      - tags sentiment,
      - suggests push true/false,
      - flags same-batch duplicates (duplicate_of),
      - flags known events (known_event: same story as something already seen
        in the last NEWS_RETENTION_DAYS - this REPLACES the old separate
        semantic-dedup AI call, halving AI calls per ticker per run).

    Chinese-language news about the company or its subsidiaries is explicitly
    weighed heavily (that is the edge the user wants). One call per ticker
    keeps token usage low. Falls back to sensible defaults on any error.
    Returns the same list of items, enriched in place.
    """
    if not items:
        return items
    base = config.get("ai_base_url") or DEFAULT_AI_BASE
    model = config.get("ai_model") or DEFAULT_AI_MODEL
    key = secrets.get("ai_api_key", "")
    if not key:
        # FAIL CLOSED, for the same reason an AI outage does (below): without a
        # model there is no relevance/importance judgement at all. This branch
        # used to give every item importance 5 and push=True, so a missing or
        # mistyped key produced a digest of raw, unscored headlines - and with
        # push_mode=all (the default) nothing else stopped them.
        print("  [warn] No AI API key set - items will be STORED but NOT pushed.",
              file=sys.stderr)
        for it in items:
            it["title_en"] = it.get("title", "")
            it["summary"] = ""
            it["category"] = "other"
            it["importance"] = 1
            it["sentiment"] = "neutral"
            it["push"] = False
            it["_ai_unavailable"] = True
            it["reason"] = "No AI API key - stored only"
            it["impact"] = ""
            it["is_dup"] = False
            it["is_known"] = False
        return items

    by_ticker = {}
    for it in items:
        by_ticker.setdefault(it.get("ticker", ""), []).append(it)

    enriched = []
    for ticker, ticker_items in by_ticker.items():
        meta = meta_map.get(ticker, {}) or {}
        # Normalize - the lookup file is AI-grown and could hold odd shapes
        # (a string where a list belongs); never let that crash the run.
        name_zh = str(meta.get("name_zh") or ticker)
        name_en = str(meta.get("name_en") or "")
        subs = ("、".join(str(x) for x in (meta.get("subsidiaries_zh") or [])
                          if str(x).strip())) or "its subsidiaries"
        site = str(meta.get("website") or "")
        lines = []
        for i, it in enumerate(ticker_items, 1):
            entry = {
                "number": i,
                "source": it.get("source", ""),
                "lang": it.get("lang", "en"),
                "title": it.get("title", ""),
                # NO url. Google News wraps every link in a ~600-800 character
                # opaque id, and nothing in the requested schema uses it: on a
                # 40-item run that was 15k characters (~4-5k tokens) of pure
                # waste on the one call that dominates the bill. The model
                # matches on title/snippet anyway.
                "host": _domain_of(it.get("url", ""))[:60],
                # Original publish date (ET, '' if undated) - lets the model
                # recognize RECYCLED old stories and veto them (known_event).
                "published": it.get("published_at") or _normalize_pub(it.get("date", "")),
            }
            if it.get("snippet"):
                entry["snippet"] = it["snippet"][:160]
            lines.append(entry)
        # Folded semantic dedup: show what has already been seen for this
        # ticker so the model can flag recycled/same-event stories
        # (known_event) - this replaces the old separate dedup AI call.
        #
        # The two blocks are labelled differently on purpose. "ALREADY SEEN
        # BEFORE THIS RUN" is the ledger up to run_start (so an item is never
        # compared against itself), while the ITEMS block is the current batch,
        # which the prompt tells the model to compare against ITSELF - that is
        # how cross-source copies of one event (different outlet, different
        # URL) get collapsed instead of filling the digest with duplicates.
        mode = prompt_mode or ("macro" if ticker == "MACRO"
                               else "global" if ticker == "GLOBAL"
                               else "sector" if ticker.endswith("~SECTOR")
                               else "ticker")
        history = (get_recent_pushed_titles(conn, ticker, limit=SEMANTIC_DEDUP_HISTORY)
                   if conn else [])
        if conn and mode in ("macro", "global"):
            # Macro/global tiers store many items without pushing them (e.g.
            # LPR unchanged, Lakala licence cancellation, forex clones). Add
            # recent stored titles so the AI flags repeat re-reports as
            # known_event instead of re-storing the same story every run.
            seen_h = {t.split("  [", 1)[0].strip().lower() for t in history}
            for t in get_recent_macro_titles(conn, ticker=ticker, days=7,
                                             limit=SEMANTIC_DEDUP_HISTORY):
                key = t.split("  [", 1)[0].strip().lower()
                if key and key not in seen_h:
                    seen_h.add(key)
                    history.append(t)
            history = history[:SEMANTIC_DEDUP_HISTORY + 15]
        hist_lines = [f"- {t}" for t in history]
        if mode in ("macro", "global"):
            # Macro tiers: framed around impact on the user's ACTUAL holdings -
            # this used to name three tickers of one portfolio, so any other
            # watchlist got its impact lines written about the wrong companies.
            holdings = portfolio_brief(config)
            analyst = ("You are a China macro analyst. Below are major China "
                       "policy / market news items found today (already gated "
                       "as macro-relevant).\n"
                       if mode == "macro" else
                       "You are a global-markets analyst. Below are US/global "
                       "market news items that could move the user's holdings.\n")
            impact_scope = (
                f"what this means for the user's holdings ({holdings}) - e.g. "
                "'cheaper funding for its lending arm' or 'tighter loan rules "
                "pressure origination volume'; empty string if not applicable"
                if mode == "macro" else
                f"what this means for the user's holdings ({holdings}); "
                "empty string if not applicable")
            prompt = (
                analyst
                + prompt_extra
                + relevance_test_prompt(config)
                + "For EACH item return one JSON object with keys:\n"
                "  number, relevant (true/false - see the RELEVANCE TEST above), "
                "title_en (concise English translation), summary (one "
                "English sentence), category (one of monetary, fiscal, "
                "regulatory, fintech_reg, market, geopolitical, other), "
                "importance (integer 1-10), sentiment "
                "(positive/negative/neutral), push (true if the user must know "
                "about it NOW), duplicate_of (number of an earlier item that is "
                "the same event, else null), known_event (true if same as an "
                "ALREADY SEEN headline), reason (one short English sentence why "
                "it matters), impact (one short English sentence: "
                + impact_scope + ").\n"
                "A relevant=false item still needs its object: set importance 1, "
                "push false and leave impact empty.\n"
                "Return ONLY a JSON array of these objects, same order as the items.\n\n"
                "ALREADY SEEN BEFORE THIS RUN:\n"
                + ("\n".join(hist_lines) if hist_lines else "(none)")
                + "\n\nITEMS (all from THIS run - compare THESE against each other):\n"
                + json.dumps(lines, ensure_ascii=False)
            )
        elif mode == "sector":
            # Sector tier: industry news that never mentions the company. The
            # prompt is explicit that this is CONTEXT, not a company event.
            prompt = (
            f"The items below are INDUSTRY/sector news relevant to the business "
            f"area of the stock {ticker}"
            f"{(' (' + name_zh + ')') if name_zh and name_zh != ticker else ''}. "
            f"They do NOT mention the company itself - they are context.\n"
            + prompt_extra +
            "For EACH item return one JSON object with keys:\n"
            "  number, title_en (concise English translation), summary (one "
            "English sentence), category (one of regulatory, market, "
            "press_release, other), importance (integer 1-10), sentiment "
            "(positive/negative/neutral), push (true only if this sector "
            "development is material for the company's business), "
            "duplicate_of (number of an earlier item that is the same event, "
            "else null), known_event (true if same as an ALREADY SEEN headline), "
            f"reason (one short English sentence why the sector context matters "
            f"for {ticker}), impact (one short English sentence: what this "
            f"means for {ticker}'s business or stock; empty string if not "
            "applicable).\n"
            "Return ONLY a JSON array of these objects, same order as the items.\n\n"
            "ALREADY SEEN BEFORE THIS RUN:\n"
            + ("\n".join(hist_lines) if hist_lines else "(none)")
            + "\n\nITEMS (all from THIS run - compare THESE against each other):\n"
            + json.dumps(lines, ensure_ascii=False)
            )
        else:
            today_str = (str(run_start or "")[:10]
                         or datetime.now(EASTERN).strftime("%Y-%m-%d"))
            prompt = (
            f"You are an investor's news analyst for the stock {ticker} "
            f"({name_zh}{(' / ' + name_en) if name_en else ''}"
            f"{(' | official site: ' + site) if site else ''}).\n"
            f"TODAY'S DATE (ET): {today_str}.\n"
            f"Chinese-language news about this company or its subsidiaries "
            f"(e.g. {subs}) is especially valuable - weigh it heavily; it often "
            f"contains information English media misses.\n"
            + prompt_extra
            + "Below are NEW items found today. Each has a number, source, "
            "language, title, publish date, and a short snippet.\n"
            "ENTITY RELEVANCE RULE: set relevant=true ONLY if the item is "
            f"genuinely about {ticker} ({name_zh}"
            f"{(' / ' + name_en) if name_en else ''}) or its own subsidiaries/brands. "
            "Set relevant=false if the headline is about a DIFFERENT company or "
            "person that happens to share a ticker/surname/substring (e.g. Korea's "
            "LX Semicon / LX Pantos / LX Hausys / LX International is NOT LexinFintech; "
            "a person surnamed Lu is NOT Lufax; generic market roundups where this "
            "company is not a real subject). For relevant=false items set "
            "importance=1, push=false, impact=''.\n"
            "FRESHNESS RULE: only set known_event=true if this item describes "
            "the SAME underlying event as one of the ALREADY SEEN headlines below, "
            "or is an obviously recycled old story from months ago. Do NOT mark "
            "an unseen recent filing, HKEX notice, or corporate action from the "
            "last couple of weeks as known_event if it is NOT in ALREADY SEEN.\n"
            "SAME STORY RULE: the items below come from MANY outlets, so "
            "several of them are usually the SAME story reported by different "
            "sources (e.g. one earnings release covered by four outlets). "
            "Exactly ONE item per story may be pushed. Pick the single best "
            "one (prefer the Chinese-language original or the most specific "
            "report) and mark every other copy duplicate_of that item's "
            "number. Two items are the same story when they describe the same "
            "event - even if the wording, the outlet and the URL differ. An "
            "item that is merely about the same INDUSTRY or the same broad "
            "topic is NOT a duplicate; it is a separate story.\n"
            "For EACH item return one JSON object with keys:\n"
            "  number (the item's number), relevant (true/false - see ENTITY "
            "RELEVANCE RULE above), title_en (concise English "
            "translation; keep as-is if already English), summary (one English "
            "sentence), category (one of filing, earnings, press_release, "
            "analyst, regulatory, ownership, delisting, fraud, other), "
            "importance (integer 1-10: 8-10 = "
            "must-know for an investor such as earnings, regulatory action, "
            "M&A, major product or subsidiary news; 6-7 = significant; <6 = "
            "routine), sentiment (positive/negative/neutral), push (true only "
            "if the user should be alerted right now - material and not spam), "
            "duplicate_of (the 1-based number of an EARLIER item in this list "
            "that describes the SAME event, e.g. the same article syndicated "
            "under two URLs; null if this item is not a duplicate of an "
            "earlier one), "
            "known_event (true if this item describes the SAME underlying "
            "event as one of the ALREADY SEEN headlines below - possibly "
            "translated, possibly re-published under a new URL; false if it "
            "is genuinely new), "
            "reason (one short English sentence why it matters), "
            "impact (one short English sentence: what this means for the "
            "company's business or stock - e.g. 'this could pressure next "
            "quarter's loan volume'; empty string '' if routine or not "
            "applicable).\n"
            "Return ONLY a JSON array of these objects, same order as the items.\n\n"
            "ALREADY SEEN BEFORE THIS RUN (do NOT use these to compare the "
            "items below against each other):\n"
            + ("\n".join(hist_lines) if hist_lines else "(none)")
            + "\n\nITEMS (all from THIS run - compare THESE against each other):\n"
            + json.dumps(lines, ensure_ascii=False)
        )
        print(f"  AI analysis {ticker}: {len(ticker_items)} item(s), one batched call...")
        content = _chat(base, model, key,
                        "You are a precise JSON-returning assistant.", prompt)
        by_num = {}
        parsed = _parse_json_array(content) if content else None
        if parsed:
            for obj in parsed:
                try:
                    by_num[int(obj.get("number"))] = obj
                except Exception:
                    continue
        # FAIL CLOSED. If the AI answered nothing usable (outage, timeout after
        # its retries, or a truncated response to a large batch), every item used
        # to take the `obj = {}` defaults - importance 5 and push=True - which
        # pass the floor of 4, so an outage pushed up to 10 unscored headlines
        # AND wrote them into the repeat/event ledger, hiding the better coverage
        # that followed. Unscored now means un-pushable: nothing is sent, the
        # rows are still stored for browsing, and the next run retries.
        def _parse_bool(val, default):
            if isinstance(val, bool):
                return val
            if isinstance(val, (int, float)):
                return bool(val)
            if isinstance(val, str):
                low = val.strip().lower()
                if low in ("true", "yes", "1"):
                    return True
                if low in ("false", "no", "0", "null", "none", ""):
                    return False
            return default

        ai_failed = not by_num
        if ai_failed:
            print(f"  [warn] AI analysis {ticker}: no usable response - storing "
                  f"{len(ticker_items)} item(s) WITHOUT pushing them.",
                  file=sys.stderr)
        raw_dup = {}
        by_idx = {}
        for i, it in enumerate(ticker_items, 1):
            raw_obj = by_num.get(i)
            missing = ai_failed or not isinstance(raw_obj, dict)
            obj = raw_obj if isinstance(raw_obj, dict) else {}
            dup_of = obj.get("duplicate_of")
            try:
                dup_num = int(dup_of) if dup_of not in (None, "", "null") else None
            except Exception:
                dup_num = None
            raw_dup[i] = dup_num
            by_idx[i] = it
            it["_number"] = i
            it["_dup_of"] = dup_num
            it["is_dup"] = False
            # Both macro/global AND ticker modes now ask the model a direct
            # relevance question. None means "the model was not asked or
            # answered nothing".
            it["relevant"] = _parse_bool(obj.get("relevant"), None)
            it["title_en"] = str(obj.get("title_en") or it.get("title") or "").strip()
            it["summary"] = str(obj.get("summary") or "").strip()
            it["category"] = str(obj.get("category") or "other").strip()
            try:
                it["importance"] = max(1, min(10, int(obj.get("importance") or 5)))
            except Exception:
                it["importance"] = 5
            it["sentiment"] = str(obj.get("sentiment") or "neutral").strip()
            if missing:
                # No usable AI response for this item: unscored means UN-PUSHABLE.
                it["importance"] = 1
                it["push"] = False
                it["_ai_unavailable"] = True
                it["reason"] = "AI analysis unavailable - stored only"
            elif it["relevant"] is False:
                it["importance"] = 1
                it["push"] = False
                it["reason"] = str(obj.get("reason") or "Not about this company").strip()
            else:
                it["push"] = _parse_bool(obj.get("push"), True)
                it["reason"] = str(obj.get("reason") or "").strip()
            it["impact"] = "" if it["relevant"] is False else str(obj.get("impact") or "").strip()
            it["is_known"] = False if missing else _parse_bool(obj.get("known_event"), False)
            enriched.append(it)
        # Second pass: resolve duplicate_of pointers (supports forward references
        # like #1 -> #3 when #3 is the Chinese original, and transitive chains
        # #3 -> #2 -> #1, while breaking any cycles safely).
        valid_targets = {i for i, it in by_idx.items()
                         if not it.get("_ai_unavailable") and it.get("relevant") is not False}
        for i, it in by_idx.items():
            if i not in valid_targets:
                it["_dup_of"] = None
                continue
            target = raw_dup.get(i)
            if target is None or target == i or target not in valid_targets:
                it["_dup_of"] = None
                continue
            cur = target
            visited = {i}
            while cur is not None:
                if cur in visited:
                    # Cycle: elect the lowest item number in the cycle as canonical.
                    cur = min(visited)
                    break
                visited.add(cur)
                nxt = raw_dup.get(cur)
                if nxt is None or nxt == cur or nxt not in valid_targets:
                    break
                cur = nxt
            if cur is not None and cur != i and cur in valid_targets:
                it["is_dup"] = True
                it["_dup_of"] = cur
            else:
                it["is_dup"] = False
                it["_dup_of"] = None
        n_dups = sum(1 for it in ticker_items if it.get("is_dup"))
        n_known = sum(1 for it in ticker_items if it.get("is_known"))
        n_irrel = sum(1 for it in ticker_items if it.get("relevant") is False)
        if n_dups or n_known or n_irrel:
            print(f"  AI dedup/relevance {ticker}: {n_dups} same-batch duplicate(s) + "
                  f"{n_known} known/recycled + {n_irrel} irrelevant (not pushed).")
    return enriched


# ---------------------------------------------------------------------------
# Seen-history for the folded AI dedup
# ---------------------------------------------------------------------------
SEMANTIC_DEDUP_HISTORY = 20


def get_recent_pushed_titles(conn, ticker, limit=SEMANTIC_DEDUP_HISTORY):
    """
    The "ALREADY REPORTED TO THE USER" history for one ticker, newest first.

    This reads `pushed_stories` - the ledger of what actually went out - rather
    than the `seen` ledger, which holds EVERY item ever fetched. Feeding the
    model the fetch log meant ~91% of its "already seen" list was junk that was
    never sent: price-ticker pages ("HUIZ|Huize Holding Ltd|Price:1.480|
    Chg%:-0.010"), product FAQ pages, and duplicate spam. The model was being
    told those were news the user had already received, which is one route by
    which genuinely new items got marked known_event and suppressed.

    "Already seen" should mean "already delivered", so it now does.
    """
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT title, pushed_at FROM pushed_stories WHERE ticker=? "
            "ORDER BY pushed_at DESC LIMIT ?", (ticker, limit)).fetchall()
    except Exception:
        return []
    return [f"{r[0]}  [sent {str(r[1])[:10]}]" for r in rows if r[0]]


def get_recent_macro_titles(conn, ticker="MACRO", days=7,
                            limit=SEMANTIC_DEDUP_HISTORY):
    """
    Recent stored/pushed titles for the MACRO / GLOBAL tiers (newest first).

    Unlike per-ticker feeds, macro stories are frequently stored without being
    pushed (importance 4-5, or below the macro push threshold). Reading only
    `pushed_stories` left the macro AI blind to stories it had already stored a
    few hours earlier (e.g. LPR unchanged, Lakala licence cancellation), so the
    same event kept being re-scored and re-stored on subsequent runs.
    """
    if conn is None:
        return []
    cutoff = (datetime.now(EASTERN) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        rows = conn.execute(
            "SELECT COALESCE(NULLIF(title_en, ''), title_raw), first_seen "
            "FROM news WHERE ticker=? AND first_seen >= ? "
            "ORDER BY first_seen DESC LIMIT ?",
            (ticker, cutoff, limit)).fetchall()
    except Exception:
        return []
    return [f"{r[0]}  [seen {str(r[1])[:10]}]" for r in rows if r[0]]




# Global-markets patterns: genuinely systemic US/global news that moves
# Chinese ADRs. Kept SEPARATE from the China-macro tier (below) so a Fed
# headline no longer arrives labelled as "China macro".
GLOBAL_MARKET_PATTERNS = [
    r"美联储", r"鲍威尔", r"沃勒", r"FOMC", r"非农", r"美国CPI|CPI数据",
    r"ADP数据|ADP就业", r"联邦基金利率", r"点阵图",
    # Tolerate the words BETWEEN the country and the indicator: "美国9月PPI同比
    # 增长6.3% 远超市场预期" did NOT match the old "美国PPI" pattern, so a
    # genuinely systemic inflation surprise was dropped while a Fed official's
    # small talk passed the gate.
    r"美国.{0,8}(CPI|PPI|PCE|通胀)", r"(CPI|PPI|PCE)(同比|环比|数据|增速)?",
    r"美国国债收益率|美债收益率", r"华尔街|标普500|纳斯达克指数|道琼斯",
    r"美股", r"美元指数", r"人民币汇率|离岸人民币",
    # Non-China central banks / economies: a foreign rate decision is global
    # markets news, NOT China macro, even though the headline says 加息.
    r"欧洲央行|欧央行|ECB", r"日本央行|日银", r"英国央行|英格兰银行",
    r"韩国央行|澳洲联储|加拿大央行|瑞士央行",
]
# What makes a central-bank mention MARKET-MOVING rather than small talk. A
# central bank NAME alone is no longer enough: "美联储哈马克表示：民间见闻信息可
# 提供重要的经济参考依据" reached the macro tier (it is in the user's junk list)
# purely because it says 美联储. A rate action or a hard data point is news.
SYSTEMIC_MARKERS = (
    r"降息|加息|利率决议|决议|会议纪要|纪要|缩表|扩表|点阵图|加息押注|降息押注",
    r"CPI|PPI|PCE|非农|失业率|就业数据|通胀|通缩|利率区间|基准利率",
)
# The subset of those patterns that unambiguously identifies a FOREIGN subject:
# a foreign central bank or a US-economy datapoint. An item matching one of
# these never counts as China macro unless it ALSO carries a strong China
# anchor (see is_macro). Generic market words (美股/美债/华尔街) are NOT here:
# they are useful for labelling the global tier but too weak to overrule a
# China headline.
FOREIGN_CENTRAL_BANK_PATTERNS = [
    r"美联储", r"鲍威尔", r"沃勒", r"FOMC", r"欧央行", r"欧洲央行", r"ECB",
    r"日本央行", r"日银", r"英国央行", r"英格兰银行", r"韩国央行",
    r"澳洲联储", r"加拿大央行", r"瑞士央行", r"美国非农", r"美国CPI",
]
# US / foreign sovereign and market subjects: an item about these that carries
# no China anchor is GLOBAL MARKETS news, not China macro. This is what keeps
# "美国财政部8周期国库券中标利率" and "华尔街警告美国AI债务扩张" out of the
# China section.
FOREIGN_SUBJECT_PATTERNS = FOREIGN_CENTRAL_BANK_PATTERNS + [
    r"美国财政部", r"美国国债", r"美债", r"华尔街", r"标普500",
    r"纳斯达克", r"道琼斯", r"美股",
    # Broad country/region list. Without this, a headline naming a central bank
    # the list above does not name ("匈牙利央行降息25个基点") read as China macro
    # just because it contains 央行 + 降息. Hong Kong / Macau / Taiwan are
    # deliberately absent: they are China-adjacent and their news is relevant
    # to these ADRs.
    r"美国", r"欧洲", r"欧元区", r"欧盟", r"日本", r"英国", r"德国", r"法国",
    r"意大利", r"西班牙", r"葡萄牙", r"爱尔兰", r"荷兰", r"比利时", r"卢森堡",
    r"奥地利", r"瑞士", r"瑞典", r"挪威", r"丹麦", r"芬兰", r"冰岛", r"波兰",
    r"捷克", r"斯洛伐克", r"匈牙利", r"罗马尼亚", r"保加利亚", r"希腊",
    r"克罗地亚", r"斯洛文尼亚", r"塞尔维亚", r"乌克兰", r"俄罗斯", r"白俄罗斯",
    r"土耳其", r"格鲁吉亚", r"亚美尼亚", r"阿塞拜疆", r"哈萨克斯坦",
    r"乌兹别克斯坦", r"以色列", r"沙特", r"阿联酋", r"卡塔尔", r"科威特",
    r"巴林", r"阿曼", r"伊朗", r"伊拉克", r"埃及", r"南非", r"尼日利亚",
    r"肯尼亚", r"摩洛哥", r"突尼斯", r"阿尔及利亚", r"巴西", r"墨西哥",
    r"阿根廷", r"智利", r"哥伦比亚", r"秘鲁", r"委内瑞拉", r"乌拉圭",
    r"巴拉圭", r"玻利维亚", r"厄瓜多尔", r"印度", r"巴基斯坦", r"孟加拉",
    r"斯里兰卡", r"尼泊尔", r"泰国", r"越南", r"菲律宾", r"马来西亚",
    r"新加坡", r"印度尼西亚", r"印尼", r"文莱", r"柬埔寨", r"老挝", r"缅甸",
    r"蒙古", r"韩国", r"朝鲜", r"澳大利亚", r"新西兰", r"加拿大", r"斐济",
]
# Strong, specific CHINA-policy anchors. One of these is enough to make a
# headline count as China macro on its own.
#
# NOTE: generic rate-move vocabulary (降息/加息/降准/逆回购/非农/关税) is
# deliberately NOT here. "ECB hikes 25bp" also matches 加息 and 逆回购-like
# wording, so treating those as anchors put a European Central Bank decision in
# the CHINA MACRO section. Generic monetary words only count as one half of the
# two-distinct-hits test; these anchors are the China-specific policies.
STRONG_MACRO_PATTERNS = [
    r"LPR", r"贷款市场报价利率", r"MLF", r"存款准备金",
    r"特别国债", r"专项债", r"国常会", r"政治局",
    r"中央经济工作会议", r"中央金融工作会议",
    r"助贷", r"网络小贷", r"网络小额贷款", r"互联网小额贷款",
    r"消费金融", r"金融监管总局", r"银保监会", r"国家金融监督管理总局",
    # The FULL regulator name, because the abbreviation is not a substring of it:
    # "中国证券监督管理委员会" does not contain "证监会".
    #
    # NOT here (and this matters): bare 证监会, 证券交易所, 行政处罚. Those are
    # company-level announcement words - "翔丰华：向特定对象发行股票获证监会同意
    # 注册批复" became a China-macro item that way. The full regulator name is a
    # policy signal; "证监会" alone is not.
    r"中国证券监督管理委员会", r"证券监督管理委员会",
    r"互联网金融", r"互联网贷款", r"小额贷款", r"现金贷",
    r"中概股", r"中国金龙", r"退市新规", r"实体清单", r"出口管制",
    r"财政部", r"国家发改委",
]


# China-side monetary anchors. A story carrying one of these is a China story
# even when it also mentions the Fed/ECB ("中国央行下调LPR 应对美联储加息").
#
# NOTE: a bare 央行 is deliberately NOT an anchor - it is a substring of
# 欧洲央行 / 英国央行 / 日本央行, so including it made ECB and BoE headlines look
# like China stories. Foreign bank names (美联储/欧洲央行/...) are likewise never
# anchors.
#
# NOTE: the generic rate-move words (降息 / 降准 / 逆回购) are also NOT anchors.
# They appear in every country's rate headlines, so treating them as China
# anchors made "匈牙利央行降息25个基点" a China-macro item. They still count as
# one of the two hits in macro_score for a headline with no foreign subject
# ("央行降准").
CHINA_ANCHOR_PATTERNS = [
    r"中国央行", r"中国人民银行", r"人民银行", r"LPR",
    r"贷款市场报价利率", r"MLF", r"存款准备金",
    # A China index is a China story even though its name contains 纳斯达克.
    r"中国金龙", r"中概股",
    # Unambiguous China markers. They matter because the generic rate words are
    # NOT anchors: "央行降息 美联储加息预期降温 人民币汇率走强" is still a China
    # story (人民币), while "匈牙利央行降息25个基点" has none of these and stays
    # out of the China section.
    r"人民币", r"A股", r"沪深", r"上证", r"深证", r"创业板", r"科创板",
    # Unambiguous China policy / regulatory / trade-friction anchors so China
    # policy headlines mentioning the US or another country stay in China macro
    # (bare 财政部 is deliberately excluded so 美国财政部 remains foreign-only).
    r"金融监管总局", r"银保监会", r"国家发改委", r"国常会", r"政治局",
    r"中国财政部", r"中国证监会", r"中国证券监督管理委员会",
    r"助贷", r"消费金融", r"实体清单", r"出口管制", r"反制关税",
    r"中国.{0,12}(?:关税|制裁|科技企业|半导体|芯片)",
]


def is_foreign_central_bank(text):
    """True when the text is about a NON-China central bank / economy."""
    return has_foreign_subject(text)


def has_foreign_subject(text):
    """True when the text's subject is foreign (a non-China central bank, the
    US Treasury, US equities...). See FOREIGN_SUBJECT_PATTERNS."""
    if not text:
        return False
    return any(re.search(p, text) for p in FOREIGN_SUBJECT_PATTERNS)


def _foreign_subject_only(text):
    """
    The item's subject is foreign AND it carries no China anchor.

    This is the single rule that keeps the two macro tiers mutually exclusive:
    "ECB hikes 25bp" and "美国财政部回购国债" are global, while
    "中国央行下调LPR 应对美联储加息" is China macro (it has a China anchor).
    """
    if not text or not has_foreign_subject(text):
        return False
    return not any(re.search(p, text) for p in CHINA_ANCHOR_PATTERNS)


def _macro_extra_hits(text, extra):
    """Match user-configured macro_keywords safely as literals (case-insensitive)."""
    hits = []
    for raw in (extra or []):
        kw = str(raw or "").strip()
        if kw and re.search(re.escape(kw), text, re.IGNORECASE):
            hits.append(kw)
    return hits


def macro_score(text, extra=None):
    """(number of distinct China-macro patterns matched, pattern list)."""
    if not text:
        return 0, []
    hits = [p for p in MACRO_KEYWORDS if re.search(p, text)]
    for kw in _macro_extra_hits(text, extra):
        if kw not in hits:
            hits.append(kw)
    return len(hits), hits


def is_macro(text, extra=None):
    """
    Free regex gate: does this item look like BIG China macro news?

    A single generic hit is not enough. '加息' or '关税' alone used to qualify
    US Fed and tariff headlines as China macro, which is how the CHINA MACRO
    section ended up carrying US non-farm payrolls, Fed commentary and even an
    ECB rate decision. So:
      - a foreign central bank / US economy reference alone never qualifies;
      - one hit only counts when it is a strong, specific China-policy pattern;
      - two distinct hits always count (a China story mentioning the Fed too
        still qualifies).
    """
    if not text:
        return False
    # A PURE foreign central bank / US-economy reference is never China macro,
    # however many generic 加息/逆回购-style words the headline also carries
    # ("ECB hikes 25bp, Lagarde flags sticky inflation"). A China anchor wins:
    # "中国央行下调LPR 应对美联储加息" is a China story.
    if _foreign_subject_only(text):
        return False
    hits, _matched = macro_score(text, extra)
    if hits >= 2:
        return True
    if any(re.search(p, text) for p in STRONG_MACRO_PATTERNS):
        return True
    if _macro_extra_hits(text, extra):
        return True
    return False


def is_global_markets(text):
    """Free regex gate for the global-markets tier (see GLOBAL_MARKET_PATTERNS)."""
    if not text:
        return False
    return any(re.search(p, text) for p in GLOBAL_MARKET_PATTERNS)


def wants_macro_tier(text, extra=None):
    """
    Should the macro/global tier even SEE this item? (The one admission test.)

    A POSITIVE test: it must match a China-macro pattern or a systemic
    global-markets pattern. It must NOT be "anything that is not about one of my
    tickers" - that is how the tier filled up with Houthi missile strikes,
    KFC/Pepsi deals, Alcoa earnings, hurricanes and India's fuel tax: the broad
    country list makes almost every world-news headline a "foreign subject", and
    the old test accepted every one of them. Three further rules:
      - world drama has to clear the noise veto (is_world_noise);
      - a central-bank NAME alone is small talk - a rate action or hard data is
        required (SYSTEMIC_MARKERS);
      - the user's own macro_keywords still count as macros.
    """
    if not text:
        return False
    if is_world_noise(text) and not any(
            re.search(p, text) for p in STRONG_MACRO_PATTERNS):
        return False
    if is_macro(text, extra):
        return True
    if not is_global_markets(text):
        return False
    if any(re.search(p, text) for p in FOREIGN_CENTRAL_BANK_PATTERNS):
        return any(re.search(p, text) for p in SYSTEMIC_MARKERS)
    return True


def news_tier(text, extra=None):
    """
    Route one headline to its tier: 'macro', 'global' or 'ticker'.

    Order matters and is deliberately simple:
      1. WORLD NOISE (geopolitics, disasters, accidents, sport) -> 'ticker',
         i.e. not collected, UNLESS it carries a strong China-policy anchor;
      2. a foreign central bank / US-economy reference WITHOUT a China anchor
         -> 'global';
      3. a strong China-policy anchor -> 'macro';
      4. a China monetary anchor (央行/降息/LPR/逆回购...) -> 'macro';
      5. China sector/peer regulation (is_sector_regulation) -> 'macro';
      6. otherwise anything matching the global vocabulary -> 'global'.

    'extra' are the user's own macro_keywords (config), so a custom watchword
    routes exactly like the built-in ones.
    """
    if not text:
        return "ticker"
    if is_world_noise(text) and not any(
            re.search(p, text) for p in STRONG_MACRO_PATTERNS):
        return "ticker"
    if _foreign_subject_only(text):
        return "global"
    if any(re.search(p, text) for p in STRONG_MACRO_PATTERNS):
        return "macro"
    if is_macro(text, extra):
        return "macro"
    if is_sector_regulation(text):
        return "macro"
    if is_global_markets(text):
        return "global"
    return "ticker"


def tag_global_markets(items):
    """Label each item's news tier ('macro' / 'global' / 'ticker')."""
    for it in items:
        it["_tier"] = news_tier(f"{it.get('title', '')} {it.get('snippet', '')}")
    return items


def format_global_markets(items):
    """
    The 🌍 GLOBAL MARKETS section: systemic US/global items that move Chinese
    ADRs (Fed decisions, payrolls, CPI). Capped hard and OFF by default - a
    daily index-close recap is not actionable, but a Fed pivot is.
    """
    if not items:
        return None
    lines = ["🌍 GLOBAL MARKETS — systemic US/global items", ""]
    for it in items:
        title = _tg_esc(it.get("title_en") or it.get("title", ""))
        pub = (it.get("published_at") or _normalize_pub(it.get("date", "")) or "")
        lines.append(f"• {title}" + (f" 📅{_tg_esc(pub[:10])}" if pub else ""))
        if it.get("impact"):
            lines.append(f"    → {_tg_esc(it['impact'])}")
        append_source_lines(lines, it)
        lines.append("")
    return "\n".join(lines)


def format_sector_watch(items):
    """
    The 🏭 SECTOR section - optional (config sector_watch). Sector news that
    does NOT mention the company is only useful when it is explicitly labelled
    as sector context, so it is never mixed into the stock's own items.
    """
    if not items:
        return None
    lines = ["🏭 SECTOR CONTEXT — industry news, not company-specific", ""]
    for it in items:
        title = _tg_esc(it.get("title_en") or it.get("title", ""))
        ticker = _tg_esc(it.get("ticker", ""))
        pub = (it.get("published_at") or _normalize_pub(it.get("date", "")) or "")
        lines.append(f"• [{ticker}] {title}" + (f" 📅{_tg_esc(pub[:10])}" if pub else ""))
        if it.get("summary"):
            lines.append(f"    {_tg_esc(it['summary'])}")
        if it.get("impact"):
            lines.append(f"    → {_tg_esc(it['impact'])}")
        append_source_lines(lines, it)
        lines.append("")
    return "\n".join(lines)


def select_global_markets(items, config):
    """Top-N global-markets items by importance (default cap 2)."""
    cap = max(1, _cfg_int(config, "global_markets_max_per_run",
                          GLOBAL_MARKETS_MAX_PER_RUN))
    ranked = sorted([it for it in items if not it.get("is_dup")
                     and not it.get("is_known") and it.get("push", True)],
                    key=lambda it: it.get("importance") or 0, reverse=True)
    return ranked[:cap]


def collect_macro_items(conn, config, secrets, wire_cache, src_on,
                        initial_hours, run_start, now_utc_str,
                        max_age_hours=MAX_NEWS_AGE_HOURS):
    """
    Collect the "must know" tiers from the wires + one Google News macro query.

    This gathers BOTH the China-macro items and the global-markets items, and
    the caller splits them with news_tier(). It only ever kept is_macro() items
    before, which made the 🌍 GLOBAL MARKETS tier unreachable: a Fed, CPI or
    payrolls headline is global but NOT China macro, so it was discarded here -
    before the tier split that would have routed it to "GLOBAL". Six of seven
    real global headlines could never be collected.

    Everything is stored under the "MACRO" pseudo-ticker for the delta bookkeeping
    (one last_fetched record per source); the caller re-labels the global ones.
    """
    if not config.get("macro_enabled", True):
        return []
    if not secrets.get("ai_api_key"):
        # Nothing here can be pushed without the relevance triage (analyze_macro
        # fails closed), so collecting ~120 regulator/industry candidates per
        # run would be pure waste.
        print("  [macro] skipped: no AI API key, so the relevance triage cannot run.")
        return []
    extra = [str(k) for k in (config.get("macro_keywords") or []) if str(k).strip()]

    def wanted(text):
        """Admission test for the macro/global tiers (see wants_macro_tier)."""
        return wants_macro_tier(text, extra)

    raw_items = []
    for wire_src in ("Eastmoney724", "Sina724"):
        raw = wire_cache.get(wire_src)
        if raw is None:
            print(f"  [warn] macro: {wire_src} wire unavailable (delta not advanced).")
            continue
        if raw:
            set_last_fetched(conn, "MACRO", wire_src, now_utc_str)
        for it in raw:
            if wanted(f"{it.get('title', '')} {it.get('snippet', '')}"):
                item = dict(it)
                item["ticker"] = "MACRO"
                item["source"] = wire_src
                raw_items.append(item)
    if src_on("google_news_macro"):
        last = get_last_fetched(conn, "MACRO", "GoogleNewsMacro")
        since_dt = (datetime.strptime(last, "%Y-%m-%d %H:%M:%S").replace(tzinfo=EASTERN)
                    if last else datetime.now(EASTERN) - timedelta(hours=initial_hours))
        res = fetch_rss(google_news_url(MACRO_GNEWS_QUERY, "zh"), "MACRO", since_dt,
                        source="GoogleNewsMacro", lang="zh")
        if res is None:
            print("  [warn] macro: Google News macro query failed - NOT advancing delta.")
        else:
            for it in res:
                if wanted(f"{it.get('title', '')} {it.get('snippet', '')}"):
                    raw_items.append(it)
            set_last_fetched(conn, "MACRO", "GoogleNewsMacro", now_utc_str)

    # EXA neural macro search: finds BIG China news semantically - no regex
    # needed, catches differently-worded items (e.g. "助贷的生死时刻").
    if secrets.get("exa_api_key") and src_on("exa_macro"):
        last = get_last_fetched(conn, "MACRO", "ExaMacro")
        since_dt = (datetime.strptime(last, "%Y-%m-%d %H:%M:%S").replace(tzinfo=EASTERN)
                    if last else datetime.now(EASTERN) - timedelta(hours=initial_hours))
        res = fetch_exa(MACRO_EXA_QUERY, secrets, config, since_dt=since_dt,
                        limit=8, category="news")
        if res is None:
            print("  [warn] macro: EXA macro search failed - NOT advancing delta.")
        else:
            for it in res:
                # EXA is semantically pre-filtered, but it was the ONE path that
                # skipped the tier gate entirely: a result that is neither China
                # macro nor systemic-global could take one of the three "must
                # know" seats. It still gets no keyword gate of its own (that is
                # the point of a semantic query) - just the same tier test every
                # other macro candidate passes.
                hay = f"{it.get('title', '')} {it.get('snippet', '')}"
                if not wanted(hay):
                    continue
                item = dict(it)
                item["ticker"] = "MACRO"
                item["source"] = "ExaMacro"
                raw_items.append(item)
            set_last_fetched(conn, "MACRO", "ExaMacro", now_utc_str)

    # DeepSeek Search macro query: the Chinese in-house index with an explicit
    # date filter. It is keyword-driven (so it complements EXA's semantic
    # recall) and costs ~$0.00075 when it returns anything, which also makes it
    # the fallback that keeps the macro tier alive once EXA's credit is gone.
    if deepseek_enabled(secrets, config, "deepseek_macro"):
        last = get_last_fetched(conn, "MACRO", "DeepSeekMacro")
        since_dt = (datetime.strptime(last, "%Y-%m-%d %H:%M:%S").replace(tzinfo=EASTERN)
                    if last else datetime.now(EASTERN) - timedelta(hours=initial_hours))
        res = fetch_deepseek_search(deepseek_macro_query(since_dt), secrets, config,
                                    since_dt=since_dt, limit=10)
        if res is None:
            print("  [warn] macro: DeepSeek Search failed - NOT advancing delta.")
        else:
            added = 0
            for it in res:
                if not wanted(f"{it.get('title', '')} {it.get('snippet', '')}"):
                    continue
                item = dict(it)
                item["ticker"] = "MACRO"
                item["source"] = "DeepSeekMacro"
                raw_items.append(item)
                added += 1
            set_last_fetched(conn, "MACRO", "DeepSeekMacro", now_utc_str)
            if added:
                print(f"  [macro] DeepSeek Search added {added} candidate(s).")
    # Primary regulator sources (NFRA / CSRC / PBoC penalty announcements), via
    # the news index. These are the highest-signal items for lending and
    # insurance names - a fine is news when the regulator publishes it, not when
    # a portal writes it up.
    if src_on("regulators"):
        got_any = False
        for q in REGULATOR_SITE_QUERIES:
            res = fetch_rss(google_news_url(q, "zh"), "MACRO", None,
                            source="Regulator", lang="zh")
            if res is None:
                continue
            got_any = True
            for it in res:
                if wanted(f"{it.get('title', '')} {it.get('snippet', '')}"):
                    item = dict(it)
                    item["ticker"] = "MACRO"
                    raw_items.append(item)
        if got_any:
            print(f"  [macro] regulator site queries added "
                  f"{sum(1 for i in raw_items if i.get('source') == 'Regulator')} "
                  f"candidate(s).")

    # INDUSTRY REGULATION, searched by THEME rather than by company name. This is
    # the source that catches "15家助贷平台提交专项审计报告" / "互联网贷款自律筹备组
    # 将扩容": sector-wide rules that name no issuer, so every per-ticker gate
    # drops them and the company-name queries never return them. Free (Google
    # News + the Eastmoney search API in title scope), and admission is strict -
    # a sector noun AND a policy/action word.
    if src_on("sector_regulation"):
        added = 0
        for q in SECTOR_REGULATORY_QUERIES:
            res = fetch_rss(google_news_url(q, "zh"), "MACRO", None,
                            source="Sector", lang="zh")
            for it in (res or []):
                text = f"{it.get('title', '')} {it.get('snippet', '')}"
                if not is_sector_regulation(text):
                    continue
                item = dict(it)
                item["ticker"] = "MACRO"
                item["source"] = "Sector"
                raw_items.append(item)
                added += 1
        if added:
            print(f"  [macro] industry-regulation queries added {added} candidate(s).")

    seen_keys = set()
    subjects_seen = set()
    titles_seen = recent_stored_titles(conn, "MACRO")
    candidates = []
    for it in raw_items:
        # Same hard freshness backstop as the per-ticker path: a macro wire/
        # search hit with an ancient publish time is a recycled story.
        if _is_stale_item(it, max_age_hours):
            continue
        hay = f"{it.get('title', '')} {it.get('snippet', '')}"
        # Drop routine market chatter BEFORE storing it. The wire carries every
        # tick ("US futures extend gains", "spot silver rises 1.34%", "euro
        # extends decline", "SK Hynix up 2% premarket", single-stock moves).
        # Storing those filled the browsable database with rows that can never
        # be pushed - and, because only the top few macro items get scored, most
        # of them also showed up with no importance at all.
        if market_noise(hay):
            continue
        # Claim-farming / quote-page filler / forex-SEO scraper farms are not
        # macro news either.
        if is_junk_url(it.get("url", "")) or is_junk_content(
                f"{it.get('title', '')} {it.get('title_en', '')}"):
            continue
        # Same speaker, same run -> one story, but keyed PER SOURCE: the two wires
        # often carry different remarks from the same ministry, and one shared set
        # silently collapsed them into a single item.
        subject = wire_subject_key(it.get("title", ""))
        if subject:
            subj_key = (it.get("source", ""), subject)
            if subj_key in subjects_seen:
                continue
            subjects_seen.add(subj_key)
        key = (it["source"], it["id"])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        # Same-title guard. The macro path used to bypass it (it inserts rows
        # directly instead of going through ingest_items), so an item arriving
        # from two sources in one run was stored twice - the user saw the same
        # headline twice in the panel, at the same second.
        title_key = normalize_title(it.get("title", ""))
        if title_key and title_key in titles_seen:
            continue
        if title_key:
            titles_seen.add(title_key)
        it["published_at"] = _normalize_pub(it.get("date", ""))
        it["first_seen"] = run_start
        if is_new(conn, "MACRO", it["source"], it["id"], it["title"]):
            candidates.append(it)

    # The AI now decides relevance, so the pool is deliberately WIDER than the
    # storage cap: pool -> AI triage -> keep the relevant ones (capped). The old
    # 12-item cap meant the model only ever saw whatever the tape printed last,
    # while everything else (including the junk) was stored unfiltered.
    store_cap = max(1, _cfg_int(config, "macro_triage_pool_max",
                                MACRO_TRIAGE_POOL_MAX))
    # Collapse same-story copies BEFORE the cap: one regulatory story arrives from
    # 新浪/搜狐/雪球/界面 with four different headlines, and without this the 12
    # slots held ~6 distinct stories. Keeps the best-sourced copy of each.
    candidates, collapsed = dedupe_same_story(candidates)
    if collapsed:
        print(f"  [macro] collapsed {collapsed} same-story macro copy(ies).")
    if len(candidates) > store_cap:
        # PRIORITY, not insertion order. The cap used to take the first N
        # candidates, and the wires are collected first - so on a busy run the
        # slots went to wire items and the industry-regulation and regulator
        # candidates (the whole point of those sources) were cut off before they
        # could be scored. Sector regulation wins a seat, then regulator
        # penalties, then the semantic/Google macro query, then the wires.
        def _cap_key(it):
            prio = MACRO_SOURCE_PRIORITY.get(it.get("source", ""), 2)
            dt = _parse_pub(it.get("published_at") or it.get("date") or "")
            return (prio, -(dt.timestamp() if dt else 0))
        candidates.sort(key=_cap_key)
        print(f"  [macro] {len(candidates)} candidate(s) from the tape; sending the "
              f"top {store_cap} to the AI for relevance triage (industry/regulator "
              f"first).")
        candidates = candidates[:store_cap]
    for it in candidates:
        mark_seen(conn, "MACRO", it["source"], it["id"], it["title"], it.get("url", ""))
        it["_run_id"] = run_start
        stage_item(conn, it)          # promoted after the AI groups events
    return candidates


# ---------------------------------------------------------------------------
# Routine-market filter for the macro/global tiers
# ---------------------------------------------------------------------------
# The 7x24 wires carry the whole tape, not just news. Filtering only by
# "is this macro-ish" let the database fill with tick-by-tick market chatter:
# "US stock futures extend gains", "spot silver rises 1.34%", "euro extends
# decline against dollar, last at $1.1576", "SK Hynix up over 2% in premarket",
# "VIX falls 1.49 points", single-stock quotes. Those can never be actionable
# and only the top few macro items get an AI score, so the rest were stored with
# no importance at all - pure clutter.
ROUTINE_MARKET_PATTERNS = [
    r"盘前|盘后|premarket|pre-market|after-?hours",
    r"(涨幅|跌幅|升幅|降幅)?(扩大|收窄)(至|到)",
    r"(涨|跌|升|降)[\d.]+\s*(%|％|个百分点|个基点|点)",
    r"上涨|下跌|走高|走低|回落|反弹|跳水",
    r"报[\d.,]+\s*(美元|元|点|%|％)",
    r"最新报|现报|报收|收于|收盘价",
    r"extend(s|ed)?\s+(gains|losses|decline|rally)",
    r"(falls?|rises?|drops?|jumps?|gains?|slides?|climbs?|sinks?|retreats?|extends?|ticks?|eases?|holds?|wavers?|closes?)\b[^.;]{0,24}?\b[\d.]+\s*(%|point|bp|basis point)",
    r"(falls?|rises?|drops?|up|down)\s+(over|more than|nearly)\s+[\d.]+\s*%",
    r"创(日内|历史|阶段)?新(高|低)",
    r"一度|盘中|盘中触及",
    r"美元指数|dollar index",
    r"(欧洲|欧元|英镑|日元|美元).{0,12}(跌|涨|走低|走高|贬值|升值)",
    r"\b(euro|yen|sterling|yuan|dollar)\b[^.;]{0,40}\b(extends?|falls?|rises?|slips?|drops?|weakens?|strengthens?|gains?)\b",
    # Treasury yields / auctions / buybacks: market mechanics, not policy.
    r"(10|2|30|two|ten|thirty)[\s-]*year[^.;]{0,12}(treasury|note|bond)?[^.;]{0,12}(yield|收益率)",
    r"(国债|美债).{0,8}(收益率|回购|招标|中标|发行)",
    r"国库券|Treasury (bill|auction|buyback|note|bond)",
    r"国际金价|现货(黄金|白银|原油)|WTI|布伦特|Brent|COMEX",
    r"金价|油价|银价",
    r"VIX|恐慌指数|fear index",
    r"空头头寸|short interest",
    # Rate-odds chatter: the market's betting line, not a policy action.
    r"加息预期|降息预期|rate-?hike (odds|bets|expectations|probability)|"
    r"Fed (rate )?(odds|bets)|expects? .{0,12}(rate hike|rate cut|加息|降息)|"
    r"traders? .{0,24}(odds|bets|expect)|概率|押注|预计.{0,6}(加息|降息)",
    r"隔夜逆回购|reverse repo|RRP",
    r"外汇指数|currency index|emerging[- ]market",
    # A market reaction to a data release is still just a market reaction
    # ("After inflation data, euro extends decline..."). The release itself
    # ("US August CPI rises 3.4%") is kept by the noteworthy list.
    r"(after|following|despite|amid|on)\s+.{0,24}?\b(inflation|CPI|jobs|payroll|GDP)\b",
    # Chinese market statistics: a bare "上涨0.23%"-style move. A data RELEASE
    # states a comparison ("同比上涨3.2%", "高于预期") and is kept below.
    r"(上涨|下跌|上升|下降|回落|走高|走低|增长|下滑)\s*[\d.]+\s*(%|％|个百分点|点)",
    r"(数据|通胀数据)(公布|发布)?(后|之后)",
    # A single-stock quote with a bare move verb: "SK海力士盘前跌3.05%，现报141.65
    # 美元" (live triage let one through as relevant because its snippet mentioned
    # a CPI print). The patterns above need a longer verb (下跌/回落) or English
    # wording, so bare 涨/跌 slipped past.
    r"(盘前|盘后|现报|收报|早盘|尾盘)?\s*[\u4e00-\u9fffA-Za-z0-9.]{2,12}(涨|跌|升|降)\s*[\d.]+\s*%",
]
# Two or more ticker moves in one headline is a tape recap, not news. Catches
# bare move verbs too ("SK海力士盘前跌3.05%"), which the longer Chinese patterns
# above miss.
_MOVE_RE = re.compile(
    r"[\u4e00-\u9fffA-Za-z0-9.]{2,12}\s*(涨|跌|升|降)\s*[\d.]+\s*%"
    r"|[\u4e00-\u9fff]{2,10}\s*[-+]\s*[\d.]+\s*%")
# Macro data releases ("CPI同比上涨3.2%", "PPI同比下降2.5%", "消费贷利率下降0.3%")
# are NOT equity tape moves and must not trigger the tape-recap short-circuit.
_MACRO_DATA_MOVE_RE = re.compile(
    r"(?:同比|环比|利率)[^\s,，。；;]{0,4}(?:涨|跌|升|降)\s*[\d.]+\s*%")
INDEX_RE = re.compile(r"(?<!价格)(?<!物价)指数|(?<!price )index", re.IGNORECASE)
# Words that mark a headline as a session/quote report rather than a story.
_TAPE_CONTEXT_RE = re.compile(r"盘前|盘后|现报|收报|早盘|尾盘|中概股|premarket|pre-market")
# A market item that ALSO carries one of these is real macro news and is kept.
# Deliberately NARROW: an actual policy ACT or a data RELEASE, never the
# market's reaction to one, and never the market's odds on one.
NOTEWORTHY_MARKET_PATTERNS = [
    r"加息\s*\d|降息\s*\d|上调.{0,6}利率|下调.{0,6}利率",
    r"(hikes?|cuts?|raises?|lowers?)\s+(rates?|the (benchmark|policy) rate)",
    r"利率决议|议息会议|点阵图|政策声明",
    # A data release: the noun followed by a reported change (never a bare
    # mention of "inflation data", which is usually a market reaction).
    r"(CPI|通胀|inflation|PPI|非农|payrolls?|失业率|GDP|出口|进口)"
    r"\s*(同比|环比)?\s*(rise|rose|rises|fall|fell|falls|jump|jumps|climb|climbs|"
    r"slow|slows|accelerat|ease|eases|beat|beats|miss|misses|print)",
    # Chinese data release: needs a comparison, which market stats lack.
    r"(同比|环比|超预期|高于预期|低于预期|不及预期|超出预期)",
    r"(CPI|GDP|非农|通胀)\s*(数据)?\s*(公布|发布|出炉)",
    r"衰退|recession", r"刺激|stimulus", r"关税|tariff", r"制裁|sanction",
    r"降准|LPR|MLF|存款准备金|货币政策|宽松|紧缩",
    r"助贷|消费金融|小额贷款|互联网贷款|贷款新规",
    r"证监会|金融监管总局|银保监会|国务院|发改委|政治局",
    r"中央金融|中央经济|国常会|中国金龙|中概股",
]
ROUTINE_MARKET_RE = re.compile("|".join(ROUTINE_MARKET_PATTERNS), re.IGNORECASE)
NOTEWORTHY_MARKET_RE = re.compile("|".join(NOTEWORTHY_MARKET_PATTERNS),
                                  re.IGNORECASE)


def market_noise(text):
    """
    True when an item is routine market chatter that should never be stored.

    It is noise when it looks like price/market reporting AND carries no
    policy-grade subject. "Fed's Powell says further hikes possible" and
    "US August CPI rises 3.4%" survive (they have a subject that matters);
    "Nasdaq 100 futures extend gains to 1%" and "SK Hynix up 2% premarket"
    do not.
    """
    if not text:
        return False
    # A headline that ENUMERATES PRICE MOVES is tape, whatever subject it also
    # name-drops. This must be checked before the noteworthy list, because such a
    # recap often carries policy-grade words as context ("...盘前跌3.05%...美国9月
    # CPI高于预期推升加息与融资成本"), and the noteworthy test used to rescue it.
    # Strip macro YoY/MoM/rate data phrases first so CPI/PPI/PCE/rate-cut
    # announcements are not mistaken for stock-tape moves.
    tape_text = _MACRO_DATA_MOVE_RE.sub(" ", text)
    moves = len(_MOVE_RE.findall(tape_text))
    if moves >= 2:
        return True
    if moves >= 1 and (_TAPE_CONTEXT_RE.search(tape_text) or INDEX_RE.search(tape_text)):
        return True
    if not ROUTINE_MARKET_RE.search(text):
        return False
    return not NOTEWORTHY_MARKET_RE.search(text)


def purge_macro_noise(conn, dry_run=False):
    """
    Delete stored macro/global rows that the new quality gate would never keep,
    plus unanalyzed macro rows that were never going to be pushed.

    The macro tier used to store EVERY candidate the wires produced and only
    score the top few, so the browsable database filled with tape chatter
    ("US futures extend gains", "SK Hynix up 2% premarket") that showed up with
    no importance at all. This removes that backlog. Pushed rows are never
    touched - they are the record of what was actually delivered.

    Returns (deleted, scanned).
    """
    rows = conn.execute(
        "SELECT id, title_raw, title_en, snippet, pushed, importance FROM news "
        "WHERE ticker IN ('MACRO', 'GLOBAL')").fetchall()
    doomed = []
    for row in rows:
        # Positional access: this connection has no row factory.
        row_id, title_raw, title_en, snippet, pushed, importance = row[:6]
        if pushed:
            continue                       # never delete what was delivered
        hay = " ".join(str(x or "") for x in (title_raw, title_en, snippet))
        if market_noise(hay):
            doomed.append(row_id)
        elif importance is None:
            # Stored but never scored, and not delivered: the wire's leftovers.
            doomed.append(row_id)
    if dry_run:
        return len(doomed), len(rows)
    for chunk_start in range(0, len(doomed), 200):
        chunk = doomed[chunk_start:chunk_start + 200]
        conn.execute("DELETE FROM news WHERE id IN (%s)"
                     % ",".join("?" * len(chunk)), chunk)
    conn.commit()
    return len(doomed), len(rows)


def translate_titles(texts, config, secrets, chunk=25):
    """
    Translate a list of Chinese headlines to English in as few AI calls as
    possible: one JSON round-trip per `chunk` headlines (measured: 12 headlines
    in one ~17s call, so the cost is negligible).

    Returns a list of the same length, with the ORIGINAL string kept for any
    entry the model did not answer - never '' , so a failed translation can
    never blank out a title.
    """
    texts = list(texts or [])
    if not texts:
        return []
    key = secrets.get("ai_api_key", "")
    if not key:
        return texts
    base = config.get("ai_base_url") or DEFAULT_AI_BASE
    model = config.get("ai_model") or DEFAULT_AI_MODEL
    out = list(texts)
    for start in range(0, len(texts), chunk):
        batch = texts[start:start + chunk]
        items = [{"n": i, "title": t} for i, t in enumerate(batch, 1)]
        prompt = (
            "Translate each Chinese headline below into concise, natural "
            "English. Keep company names, tickers, numbers and percentages "
            "as they are. Do not add commentary. If a headline is already "
            "English, repeat it unchanged.\n"
            'Return ONLY a JSON array of objects with keys "n" and "en", one '
            "per headline, in the same order.\n\n"
            "HEADLINES:\n" + json.dumps(items, ensure_ascii=False)
        )
        content = _chat(base, model, key,
                        "You are a precise JSON-returning translator.", prompt)
        parsed = _parse_json_array(content) if content else None
        if not parsed:
            print(f"  [warn] translation batch {start//chunk + 1} failed; "
                  f"keeping the original titles.", file=sys.stderr)
            continue
        by_n = {}
        for obj in parsed:
            try:
                by_n[int(obj.get("n"))] = str(obj.get("en") or "").strip()
            except Exception:
                continue
        for i in range(len(batch)):
            got = by_n.get(i + 1, "")
            if got:
                out[start + i] = got
    return out


def translate_stored_news(conn, config, secrets, limit=200, pushed_only=False,
                          ticker=None, dry_run=False):
    """
    Backfill English titles for stored rows that never got one.

    Rows end up untranslated when they are trimmed out of a busy run before the
    AI stage (they used to be stranded permanently: the old trim left them
    marked 'seen', so no later run would re-fetch them). This gives those rows
    their English title so the panel is readable.

    Returns (translated, considered).
    """
    where = ["title_raw IS NOT NULL", "title_raw != ''",
             "(title_en IS NULL OR title_en = '' OR title_en = title_raw)"]
    params = []
    if pushed_only:
        where.append("pushed = 1")
    if ticker:
        where.append("ticker = ?")
        params.append(ticker.upper())
    # Filter to Chinese titles BEFORE applying `limit`: English rows always
    # satisfy `title_en = title_raw` and otherwise burn paid LLM calls every run
    # while starving older untranslated Chinese rows.
    raw_rows = conn.execute(
        "SELECT id, title_raw FROM news WHERE " + " AND ".join(where) +
        " ORDER BY pushed DESC, id DESC", params).fetchall()
    rows = [r for r in raw_rows if is_chinese(r[1])][:limit]
    if not rows:
        return 0, 0
    if dry_run:
        return 0, len(rows)
    titles = [r[1] for r in rows]
    translated = translate_titles(titles, config, secrets)
    n = 0
    for (row_id, raw), en in zip(rows, translated):
        if en and en != raw:
            conn.execute("UPDATE news SET title_en=? WHERE id=?", (en, row_id))
            n += 1
    conn.commit()
    return n, len(rows)


# ---------------------------------------------------------------------------
# Ad-hoc ticker scan (panel "Deep search" tab)
# ---------------------------------------------------------------------------
# A one-off, READ-ONLY analysis of any ticker: discover its brands, deep-search
# the recent past, score + label each article, then summarise the overall
# sentiment. It deliberately touches NO state - no news.db, no dedup ledger, no
# company_lookup.json, no usage counters, no Telegram. That is a property of the
# code path, not a flag: none of the write helpers (insert_news, mark_seen,
# save_lookup, record_pushed_stories, set_last_fetched) are ever called here.
ADHOC_DEFAULT_DAYS = 75          # ~2.5 months
ADHOC_MAX_ARTICLES = 40          # cap for the AI scoring call


def adhoc_collect(ticker, meta, config, secrets, days=ADHOC_DEFAULT_DAYS):
    """
    Deep-search the last `days` for one ticker. Returns (items, cost) where
    cost records the paid calls actually made, so the user can see what a scan
    costs.

    Sources: Google News zh + EN (free), Eastmoney (free), Tavily news
    (recency-bounded). No EXA: it is the most expensive source and the
    relevance gate drops most of what it returns.
    """
    zh_terms = build_zh_terms(meta)
    en_terms = build_en_terms(meta)
    since = datetime.now(EASTERN) - timedelta(days=days)
    cost = {"tavily_searches": 0, "ai_calls": 0, "sources": []}
    collected = []

    # Tavily's `days` cap is small, so ask it separately with its own window.
    def tav_days():
        return max(1, min(30, days))

    # --- Google News, Chinese: one query built from the ranked names/brands ---
    if zh_terms:
        q = " OR ".join(zh_terms[:6])
        res = fetch_rss(google_news_url(q, "zh"), ticker, since,
                        source="GoogleNewsZH", lang="zh")
        if res:
            collected.extend(res)
            cost["sources"].append(f"GoogleNewsZH:{len(res)}")
    # --- Google News, English: ticker + English names/brands (quoted) ---
    en_parts = []
    for raw_t in ([f"{ticker} stock"] + en_terms[:3]):
        t = str(raw_t or "").strip().strip('"')
        if not t:
            continue
        qpart = f'"{t}"' if " " in t else t
        if qpart not in en_parts:
            en_parts.append(qpart)
    q = " OR ".join(en_parts)
    res = fetch_rss(google_news_url(q, "en"), ticker, since,
                    source="GoogleNews", lang="en")
    if res:
        collected.extend(res)
        cost["sources"].append(f"GoogleNews:{len(res)}")

    # --- Ticker-scoped primary feeds: HKEX, Yahoo Finance, Seeking Alpha, Guba ---
    hk_res = fetch_hkex_filings(ticker, since_dt=since,
                                hk_code=deepseek_hk_code(meta, ticker),
                                name_zh=meta.get("name_zh") or "")
    if hk_res:
        collected.extend(hk_res)
        cost["sources"].append(f"HKEX:{len(hk_res)}")
    yh_res = fetch_yahoo_rss(ticker, since_dt=since)
    if yh_res:
        collected.extend(yh_res)
        cost["sources"].append(f"YahooFinance:{len(yh_res)}")
    sa_res = fetch_seeking_alpha_rss(ticker, since_dt=since)
    if sa_res:
        collected.extend(sa_res)
        cost["sources"].append(f"SeekingAlpha:{len(sa_res)}")
    if zh_terms:
        gb_res = fetch_guba(ticker, since, terms=zh_terms)
        if gb_res:
            collected.extend(gb_res)
            cost["sources"].append(f"Guba:{len(gb_res)}")

    # --- Eastmoney search, one query per term (capped) ---
    if zh_terms:
        out = []
        for term in zh_terms[:EASTMONEY_MAX_QUERIES]:
            r = fetch_eastmoney_search(term, since, terms=zh_terms)
            if r:
                out.extend(r)
        if out:
            collected.extend(out)
            cost["sources"].append(f"Eastmoney:{len(out)}")

    # --- Tavily news, recency-bounded (1-2 queries) ---
    if secrets.get("tavily_api_key"):
        tav_query = " OR ".join((zh_terms[:3] + en_terms[:2]) or [ticker])
        r = fetch_tavily(tav_query, secrets, config, since,
                         limit=10, topic="news", terms=zh_terms + en_terms)
        if r is not None:
            cost["tavily_searches"] += 1
            collected.extend(r)
            cost["sources"].append(f"Tavily:{len(r)}")

    # --- DeepSeek Search: independent budget, so a scan still works when
    #     Tavily's daily/monthly cap is reached. The 600-800 char `summary`
    #     is what the scoring call reads, which is why this source is worth
    #     having even next to Tavily. ---
    if deepseek_enabled(secrets, config):
        ds_name = deepseek_name(meta, zh_terms, en_terms, ticker)
        ds_after = since.strftime("%Y-%m-%d")
        ds_query = (f"{ds_name} 新闻 after:{ds_after} lang:zh" if zh_terms
                    else f"{ds_name} news after:{ds_after}")[:128]
        r = fetch_deepseek_search(ds_query, secrets, config, since, limit=12,
                                  terms=zh_terms + en_terms)
        if r is not None:
            cost["deepseek_searches"] = cost.get("deepseek_searches", 0) + 1
            collected.extend(r)
            cost["sources"].append(f"DeepSeekSearch:{len(r)}")

    # --- keep only what is actually about this company ---
    resolved = resolve_relevance(meta)
    items, seen = [], set()
    for it in collected:
        # Eastmoney, Guba, Tavily and DeepSeekSearch return `"ticker": ""`, so
        # setdefault() left the key empty and split ai_analyze into a promptless "" batch.
        if not it.get("ticker"):
            it["ticker"] = ticker
        # Junk-host filter. The live pipeline is protected by insert_news, but a
        # scan NEVER touches the database, so that safety net never ran here and
        # a content farm linked from Google News went straight into the overview.
        if is_junk_url(it.get("url", "")):
            continue
        # Claim-farming / quote-page filler has no place in a research overview.
        if is_junk_content(f"{it.get('title', '')} {it.get('title_en', '')}"):
            continue
        # For an ad-hoc scan we keep sector-relevant items too (the user is
        # researching), but never anything unrelated to the company or sector.
        verdict = passes_relevance({"ticker": ticker, "source": it.get("source", ""),
                                    "title": it.get("title", ""),
                                    "snippet": it.get("snippet", "")}, meta, resolved)
        if verdict == "unrelated":
            continue
        raw_d = it.get("date", "")
        pub = _parse_pub(raw_d)
        if _pub_before_since(raw_d, pub, since):
            continue
        it["published_at"] = _normalize_pub(it.get("date", ""))
        key = story_key(it)
        if key in seen:
            continue
        seen.add(key)
        items.append(it)
    # Same-story collapse across sources (the same helper the live pipeline uses).
    kept, collapsed = dedupe_same_story(items)
    # Newest first, capped so the scoring call stays bounded.
    kept.sort(key=lambda i: _parse_pub(i.get("published_at") or i.get("date") or "")
              or datetime.min.replace(tzinfo=EASTERN), reverse=True)
    if collapsed:
        print(f"  [adhoc] {ticker}: collapsed {collapsed} duplicate(s) across sources.")
    return kept[:ADHOC_MAX_ARTICLES], cost


def adhoc_analyze(items, ticker, meta, config, secrets):
    """
    Score + label every article (ONE batched AI call) and then summarise the
    overall recent sentiment (a second small call). Returns (articles, overall,
    merged) where `merged` counts same-event copies folded away.

    The AI's same-event judgement is applied HERE too, not just in the live
    pipeline: the scan used to list every copy it found, so a 12-outlet
    announcement produced 12 identical rows in the overview AND skewed the
    sentiment summary, because one event counted 12 times.
    """
    if not items:
        return [], {}, 0
    enriched = ai_analyze(items, config, secrets, {ticker: meta},
                          conn=None, run_start=None, prompt_mode="ticker")
    # One entry per EVENT (canonical item + the other outlets attached).
    # `drop_known=False`: a scan is read-only research, so a recycled story is
    # history to show (flagged), not a duplicate to discard.
    canonical, dropped = _event_groups(enriched, drop_known=False)
    articles = []
    for it in canonical:
        articles.append({
            "title": it.get("title", ""),
            "title_en": it.get("title_en") or it.get("title", ""),
            "url": it.get("url", ""),
            "source": it.get("source", ""),
            "date": (it.get("published_at") or "")[:10],
            "lang": it.get("lang", "en"),
            "importance": it.get("importance"),
            "sentiment": it.get("sentiment", "neutral"),
            "category": it.get("category", ""),
            "reason": it.get("reason", ""),
            "impact": it.get("impact", ""),
            "sources_count": it.get("sources_count") or 1,
            "also_seen": it.get("also_seen") or [],
            # The model flags a recycled old story (known_event). It stays in
            # the list for reference but sorts last and is kept out of the
            # sentiment read, so stale news cannot flatter the picture.
            "recycled": bool(it.get("is_known")),
        })
    # Most important first (the point of an overview), newest as the tiebreak,
    # with recycled stories at the bottom. Two stable passes give exact
    # (recycled ASC, importance DESC, date DESC).
    articles.sort(key=lambda a: a.get("date") or "", reverse=True)
    articles.sort(key=lambda a: (1 if a["recycled"] else 0,
                                 -(a.get("importance") or 0)))

    # ---- overall sentiment: one small call over the scored headlines ----
    overall = {}
    key = secrets.get("ai_api_key", "")
    fresh = [a for a in articles if not a["recycled"]] or articles
    if key and fresh:
        base = config.get("ai_base_url") or DEFAULT_AI_BASE
        model = config.get("ai_model") or DEFAULT_AI_MODEL
        name_zh = meta.get("name_zh") or ticker
        brief = [
            {"n": i, "title": a["title_en"], "importance": a["importance"],
             "sentiment": a["sentiment"], "date": a["date"], "category": a["category"],
             "outlets": a.get("sources_count") or 1}
            for i, a in enumerate(fresh, 1)
        ]
        prompt = (
            f"Below are the {len(brief)} most relevant news items about the stock "
            f"{ticker} ({name_zh}) from the recent past, with an importance score "
            f"and a per-item sentiment already assigned.\n\n"
            "Give ONE short analysis of where the news flow currently stands.\n"
            "Return ONLY a JSON object with keys:\n"
            "  sentiment: one of bullish / bearish / neutral / mixed\n"
            "  confidence: integer 1-10 (how one-sided the news is)\n"
            "  summary: 2-4 sentences in English. Say what the dominant themes "
            "are, whether the balance of news is positive or negative, and what "
            "would change that view. Be concrete and mention the most important "
            "items. Do not repeat the list back.\n"
            "  themes: array of 2-5 very short theme labels (e.g. 'regulatory "
            "pressure', 'earnings miss', 'buyback')\n"
            "  drivers: array of up to 3 objects {title, why} for the items that "
            "matter most, referencing their titles.\n\n"
            "ITEMS:\n" + json.dumps(brief, ensure_ascii=False)
        )
        content = _chat(base, model, key,
                        "You are a precise JSON-returning equity analyst.", prompt)
        parsed = _parse_json_object(content) if content else None
        if parsed:
            counts = {"positive": 0, "negative": 0, "neutral": 0}
            for a in fresh:
                s = (a.get("sentiment") or "neutral").lower()
                counts[s if s in counts else "neutral"] += 1
            overall = {
                "sentiment": str(parsed.get("sentiment") or "neutral").lower(),
                "confidence": parsed.get("confidence"),
                "summary": str(parsed.get("summary") or "").strip(),
                "themes": [str(t) for t in (parsed.get("themes") or [])][:5],
                "drivers": parsed.get("drivers") or [],
                "counts": counts,
            }
    return articles, overall, len(dropped)


def adhoc_scan(ticker, config, secrets, days=ADHOC_DEFAULT_DAYS, refresh_profile=True):
    """
    The full ad-hoc scan: discover -> deep search -> score -> summarise.
    Writes NOTHING anywhere. Returns the JSON-ready result dict.
    """
    ticker = str(ticker or "").strip().upper()
    if not ticker:
        return {"ok": False, "error": "No ticker given."}
    result = {"ok": True, "ticker": ticker, "lookback_days": days,
              "articles": [], "overall": {}, "cost": {}}

    # 1) discover the company's names and brands WITHOUT persisting anything.
    meta = {}
    try:
        if refresh_profile:
            meta = ensure_company_meta(ticker, config, secrets, force=True,
                                       persist=False)
        else:
            meta = ensure_company_meta(ticker, config, secrets, persist=False)
    except Exception as exc:
        result["profile_error"] = str(exc)
        meta = {}
    result["profile"] = {
        "name_zh": meta.get("name_zh") or "",
        "name_en": meta.get("name_en") or "",
        "aliases_zh": list(meta.get("aliases_zh") or []),
        "subsidiaries_zh": list(meta.get("subsidiaries_zh") or []),
        "subsidiaries_other": list(meta.get("subsidiaries_other") or []),
        "search_terms_zh": build_zh_terms(meta),
        "search_terms_en": build_en_terms(meta),
        "saved": False,
    }
    if not (meta.get("name_zh") or meta.get("name_en")):
        result["ok"] = False
        result["error"] = (f"Could not identify {ticker} - no profile found. "
                           f"Check the symbol.")
        return result

    # 2) deep search over the lookback window.
    items, cost = adhoc_collect(ticker, meta, config, secrets, days=days)

    # 3) score + label, then summarise.
    articles, overall, merged = adhoc_analyze(items, ticker, meta, config, secrets)
    if secrets.get("ai_api_key"):
        cost["ai_calls"] = (1 if articles else 0) + (1 if overall else 0)
    cost["duplicates_merged"] = merged
    result["articles"] = articles
    result["overall"] = overall
    result["cost"] = cost
    if not articles:
        result["ok"] = False
        result["error"] = (f"No recent articles found for {ticker} in the last "
                           f"{days} days.")
    return result


def analyze_macro(macro_items, config, secrets, conn, run_start, pseudo="MACRO"):
    """
    ONE tiny batched AI call for the macro items (translate + score + impact
    on the user's fintech names) - typically 0-3 items, so a few hundred
    tokens per run at most. When macro_translate is off (or no AI key), falls
    back to pushing the raw Chinese headline + an English tag: ZERO AI cost.
    """
    if not macro_items:
        return []
    key = secrets.get("ai_api_key", "")
    macro_extra = [str(k) for k in (config.get("macro_keywords") or []) if str(k).strip()]
    batch_sids = [it.get("_staging_id") for it in macro_items if it.get("_staging_id")]
    # ai_analyze() already injects relevance_test_prompt(config) for macro/global
    # modes; only add tier-specific scoring guidance here.
    extra = ""
    if pseudo == "GLOBAL":
        extra += (
            "IMPORTANCE SCALE (this is the GLOBAL MARKETS tier): 8-10 = a "
            "systemic event that reprices global risk and Chinese ADRs "
            "(a Fed rate decision/pivot, an inflation or payrolls surprise, a "
            "major tariff or sanctions action); 5-7 = notable macro data or "
            "index moves; 2-4 = a routine daily session recap (index closed "
            "down 0.3%, premarket futures fell). Score routine recaps LOW and "
            "set push=false for them - the user does not need a daily index "
            "recap.\n")
    if config.get("macro_translate", True) and key:
        profile = ({"name_zh": "全球宏观", "name_en": "Global Markets",
                    "subsidiaries_zh": [], "subsidiaries_other": []}
                   if pseudo == "GLOBAL" else
                   {"name_zh": "中国宏观", "name_en": "China Macro",
                    "subsidiaries_zh": [], "subsidiaries_other": []})
        meta = {pseudo: profile, "MACRO": profile}
        # THE AI IS THE FILTER (prompt_mode ensures GLOBAL gets the global-markets
        # analyst prompt even though rows keep ticker="MACRO").
        analyzed = ai_analyze(macro_items, config, secrets, meta,
                              conn=conn, run_start=run_start,
                              prompt_mode=pseudo.lower(), prompt_extra=extra)
        # Storage: keep ONLY what the AI accepted as relevant to this portfolio.
        # The tape is ~1,400 items a run and the regex gate cannot tell a
        # hydrogen-pilot notice from a lending regulation (both are Chinese
        # policy), which is how "Sri Lanka RMB clearing bank opened in Colombo"
        # got stored. The model is asked the relevance question directly, with
        # the reject categories spelled out in the prompt.
        kept, rejected = [], []
        for it in analyzed:
            verdict = it.get("relevant")
            if verdict is False:
                it["_drop_reason"] = "ai_irrelevant"
                rejected.append(it)
                continue
            if verdict is None:
                # No verdict (the model was not asked, or the whole response was
                # unusable). Fall back to the STRICT screen - market chatter plus
                # the keyword gate - never the raw pool, which is exactly the
                # firehose this replaced.
                text = f"{it.get('title', '')} {it.get('title_en', '')} " \
                       f"{it.get('snippet', '')}"
                if market_noise(text) or not (wants_macro_tier(text, extra=macro_extra)
                                              or is_sector_regulation(text)):
                    it["_drop_reason"] = "no_ai_verdict_strict_screen"
                    rejected.append(it)
                    continue
            kept.append(it)
        store_cap = max(1, _cfg_int(config, "macro_store_max_per_run",
                                    MACRO_STORE_MAX_PER_RUN))
        kept.sort(key=lambda it: it.get("importance") or 0, reverse=True)
        if len(kept) > store_cap:
            kept = kept[:store_cap]
        if rejected or len(analyzed) != len(kept):
            print(f"  [{pseudo.lower()}] AI triage: {len(kept)} kept, "
                  f"{len(rejected)} irrelevant -> not stored.")
            for it in rejected[:6]:
                print(f"      dropped: {(it.get('title') or '')[:66]}")
        # One row per EVENT: promote the canonical item of each event into
        # `news` before writing the AI fields back (the row must exist first).
        # Pass explicit batch_sids so promoting MACRO does not close GLOBAL's
        # staging rows before GLOBAL is analyzed.
        promoted, copies, known = promote_run(
            conn, kept, run_id=None if batch_sids else run_start,
            tickers=None if batch_sids else ["MACRO"], staging_ids=batch_sids)
        if copies or known:
            print(f"  [{pseudo.lower()}] {len(kept)} item(s) -> {promoted} "
                  f"event row(s); {copies} same-event copy(ies) + {known} "
                  f"already-delivered repeat(s) not stored again.")
        for it in kept:
            update_news_ai(conn, it)
        analyzed = kept
        cap = _cfg_int(config, "macro_max_per_run", 3) if pseudo == "MACRO" \
            else _cfg_int(config, "global_markets_max_per_run", GLOBAL_MARKETS_MAX_PER_RUN)
        ranked = sorted(
            [it for it in analyzed
             if not it.get("is_dup") and not it.get("is_known") and it.get("push", True)],
            key=lambda it: it.get("importance") or 0, reverse=True)
        # The global tier additionally requires a real score: a recap the model
        # scored 3 must not occupy a seat.
        if pseudo == "GLOBAL":
            ranked = [it for it in ranked if (it.get("importance") or 0) >= 5]
        else:
            # The China-macro tier had NO floor: it is always pushed (never
            # floor-capped) on top of the digest's seats, so a routine item the
            # model scored 4 took one of the three "must know" places. A real
            # floor is what makes the section signal rather than filler.
            macro_floor = _cfg_int(config, "macro_min_importance",
                                   MACRO_MIN_IMPORTANCE)
            if macro_floor > 0:
                ranked = [it for it in ranked
                          if (it.get("importance") or 0) >= macro_floor]
        return ranked[:cap]
    # Zero-AI fallback (no key, or macro_translate off): raw Chinese headline +
    # English tag, always pushed (capped). No model filtered these, so the STRICT
    # keyword gate decides what is stored - otherwise this path recreates the
    # firehose - and the rows must be promoted explicitly, because
    # collect_macro_items now only STAGES them.
    keep = []
    for it in macro_items:
        text = f"{it.get('title', '')} {it.get('snippet', '')}"
        if market_noise(text):
            continue
        if wants_macro_tier(text, extra=macro_extra) or is_sector_regulation(text):
            keep.append(it)
    if conn is not None and (keep or batch_sids):
        promote_run(conn, keep, run_id=None if batch_sids else run_start,
                    tickers=None if batch_sids else ["MACRO"],
                    staging_ids=batch_sids)
    if len(macro_items) != len(keep):
        print(f"  [{pseudo.lower()}] no AI triage: strict gate kept {len(keep)} of "
              f"{len(macro_items)} candidate(s).")
    if not key:
        # No key at all (as opposed to the deliberate macro_translate=false
        # opt-out, which keeps its zero-AI delivery): nothing judged these, so
        # they are stored for browsing and NOT pushed. The strict regex gate is
        # not a substitute for the relevance test - it is the gate that let the
        # Sri Lanka RMB clearing bank and hydrogen-pilot notices through.
        print(f"  [{pseudo.lower()}] no AI key - {len(keep)} item(s) stored, "
              f"nothing pushed (no relevance triage available).", file=sys.stderr)
        for it in keep:
            it["title_en"] = it.get("title", "")
            it["impact"] = ""
            it["importance"] = 1
            it["push"] = False
            it["reason"] = "No AI API key - stored only"
            if conn is not None:
                update_news_ai(conn, it)
        return []
    for it in keep:
        it["title_en"] = it.get("title", "")
        it["impact"] = ""
        it["importance"] = 8 if pseudo == "MACRO" else 5
        it["push"] = True
        if conn is not None:
            update_news_ai(conn, it)
    cap = _cfg_int(config, "macro_max_per_run", 3) if pseudo == "MACRO" \
        else _cfg_int(config, "global_markets_max_per_run", GLOBAL_MARKETS_MAX_PER_RUN)
    return keep[:cap]


def format_macro(items):
    """The 'China Macro' digest section - big China policy/market news, shown
    at the top of the digest, tagged with an English label."""
    if not items:
        return None
    lines = ["📢 CHINA MACRO — big policy/market news", ""]
    for it in items:
        title = _tg_esc(it.get("title_en") or it.get("title", ""))
        tag = _tg_esc(macro_tag(f"{it.get('title', '')} {it.get('snippet', '')}"))
        pub = (it.get("published_at")
               or _normalize_pub(it.get("date", "")) or "")
        lines.append(f"• [{tag}] {title}" + (f" 📅{_tg_esc(pub[:10])}" if pub else ""))
        if it.get("impact"):
            lines.append(f"    → {_tg_esc(it['impact'])}")
        append_source_lines(lines, it)
        lines.append("")
    return "\n".join(lines)


def collect_sector_watch(sector_report, conn, config, secrets, run_start,
                         meta_map=None):
    """
    Optional 🏭 SECTOR tier (config sector_watch, default OFF).

    Items that are about the company's INDUSTRY but never mention the company
    are stored as `_sector` during ingestion. When the tier is enabled they get
    one small batched AI call per ticker and the best few (capped globally) are
    shown in a separate, clearly-labelled section - so sector context is
    available without polluting the per-stock items.

    'meta_map' is the effective per-ticker profile (company_lookup + config
    overrides). It used to be passed as an EMPTY dict, so the prompt fell back
    to the bare ticker as the company name and had no site/subsidiaries - the
    sector items were scored with less context than the ticker items.
    """
    if not config.get("sector_watch", SECTOR_WATCH_DEFAULT):
        return []
    meta_map = meta_map or {}
    pool = []
    for ticker, items in (sector_report or {}).items():
        if not items:
            continue
        batch_sids = [it.get("_staging_id") for it in items if it.get("_staging_id")]
        reviewed = ai_analyze(items, config, secrets,
                              {ticker: meta_map.get(ticker, {})}, conn=conn,
                              run_start=run_start, prompt_mode="sector",
                              prompt_extra=("IMPORTANCE SCALE (this is the "
                                            "SECTOR tier): 8-10 = a sector-wide "
                                            "change that directly alters this "
                                            "company's market (new regulation, "
                                            "a big industry shock); 5-7 = "
                                            "meaningful industry development; "
                                            "2-4 = generic industry commentary. "
                                            "Score generic commentary LOW and "
                                            "set push=false for it.\n"))
        # Scope promotion strictly to this ticker's sector staging IDs so
        # un-analyzed company news for the same ticker stays recoverable.
        promoted, copies, known = promote_run(
            conn, reviewed, run_id=None if batch_sids else run_start,
            staging_ids=batch_sids)
        if copies or known:
            print(f"  [sector] {len(reviewed)} item(s) -> {promoted} event row(s); "
                  f"{copies} copy(ies) + {known} repeat(s) not stored again.")
        for it in reviewed:
            update_news_ai(conn, it)
            if it.get("push", True) and (it.get("importance") or 0) >= 5 \
                    and not it.get("is_dup") and not it.get("is_known"):
                it["_sector"] = True
                pool.append(it)
    pool.sort(key=lambda it: it.get("importance") or 0, reverse=True)
    cap = max(1, _cfg_int(config, "sector_watch_max_per_run",
                          SECTOR_WATCH_MAX_PER_RUN))
    return pool[:cap]


def build_snapshot(conn, hours=24, limit=10):
    """
    'Manual run' digest: the most important stored items from the last
    'hours' (regardless of push state), so a manual run ALWAYS delivers
    something - the current picture - instead of 'nothing new to push'
    (which is what a normal run says when the dedup ledger has seen it all).
    Returns the formatted message, or None if there is nothing notable.
    """
    cutoff = (datetime.now(EASTERN) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        "SELECT ticker, COALESCE(NULLIF(title_en,''), title_raw), importance, "
        "category, impact, url, lang, title_raw FROM news WHERE first_seen >= ? "
        "AND importance IS NOT NULL ORDER BY importance DESC, first_seen DESC LIMIT ?",
        (cutoff, limit)).fetchall()
    if not rows:
        return None
    lines = ["📊 Manual snapshot — most important items (last 24h)", ""]
    for ticker, title, importance, category, impact, url, lang, raw in rows:
        header = f"• [{_tg_esc(ticker)}] {_tg_esc(title)}"
        if importance:
            header += f" ⭐{importance}"
        if category:
            header += f" ({_tg_esc(category)})"
        lines.append(header)
        if impact:
            lines.append(f"    → {_tg_esc(impact)}")
        append_source_lines(lines, {"url": url, "lang": lang, "title_raw": raw})
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------
# Telegram rejects messages over 4096 chars; Google News redirect URLs are
# ~600-800 chars each, so a full 10-item digest can hit ~9,000 chars. We
# split into chunks safely below the limit.
TELEGRAM_MAX_CHARS = 4000


def _safe_html_cut(block, limit):
    """Pick a split index <= limit that avoids cutting inside an HTML tag or <a>...</a>."""
    cut = block.rfind("\n", 0, limit)
    if cut <= 0:
        cut = block.rfind(" ", 0, limit)
    if cut <= 0:
        cut = limit
    # Never split inside an open <...> tag (e.g. <a href="...").
    last_lt = block.rfind("<", 0, cut)
    last_gt = block.rfind(">", 0, cut)
    if last_lt > last_gt and last_lt > 0:
        cut = last_lt
    # Never split between <a ...> and its closing </a>.
    last_a_open = block.rfind("<a ", 0, cut)
    last_a_close = block.rfind("</a>", 0, cut)
    if last_a_open > last_a_close and last_a_open > 0:
        cut = last_a_open
    return cut if cut > 0 else limit


def _split_message(message):
    """Split a long digest into <= TELEGRAM_MAX_CHARS chunks at blank lines
    (hard-splitting a single oversized block safely outside HTML tags)."""
    if len(message) <= TELEGRAM_MAX_CHARS:
        return [message]
    chunks = []
    current = ""
    for block in message.split("\n\n"):
        piece = block if not current else "\n\n" + block
        if len(current) + len(piece) <= TELEGRAM_MAX_CHARS:
            current += piece
        else:
            if current:
                chunks.append(current)
            while len(block) > TELEGRAM_MAX_CHARS:
                cut = _safe_html_cut(block, TELEGRAM_MAX_CHARS)
                chunks.append(block[:cut])
                block = block[cut:].lstrip()
            current = block
    if current:
        chunks.append(current)
    return chunks


def send_telegram(token, chat_id, message, parse_mode=None):
    """Send a digest. Returns (ok, mode) where mode is 'html' or 'plain'.

    Sent as HTML so links carry a short label instead of a 150-character URL.
    If Telegram rejects the markup (a 400 "can't parse entities"), the chunk is
    re-sent as PLAIN TEXT with the links expanded back to bare URLs - Telegram
    auto-links those, so a formatting mistake degrades the digest rather than
    silencing it. Network/timeout errors do NOT trigger the plain-text fallback
    (which would duplicate a message that Telegram already accepted).
    """
    if NO_WRITE or not token or not chat_id:
        return False, "plain"
    url = TELEGRAM_API.format(token=token)
    mode = parse_mode if parse_mode is not None else TELEGRAM_PARSE_MODE
    used_plain = False
    ok = True
    for chunk in _split_message(message):
        if not mode:
            used_plain = True
            try:
                resp = requests.post(url, timeout=15, data={
                    "chat_id": chat_id, "text": chunk})
                resp.raise_for_status()
            except Exception as exc:
                ok = False
                print(f"  [error] Telegram send failed: {exc}", file=sys.stderr)
            continue
        fallback_to_plain = False
        try:
            resp = requests.post(url, timeout=15, data={
                "chat_id": chat_id, "text": chunk, "parse_mode": mode,
                "disable_web_page_preview": "true"})
            resp.raise_for_status()
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            body = ""
            try:
                body = (exc.response.text or "")[:200] if exc.response is not None else ""
            except Exception:
                body = ""
            if status == 400:
                fallback_to_plain = True
                print(f"  [warn] Telegram rejected {mode} markup, falling back to "
                      f"plain text: {exc} {body}", file=sys.stderr)
            else:
                ok = False
                print(f"  [error] Telegram send failed ({mode}): {exc} {body}",
                      file=sys.stderr)
        if fallback_to_plain:
            used_plain = True
            # Expanding <a href="..."> back to bare URLs can push a chunk past
            # Telegram's 4096-char limit, so re-split before posting.
            for plain_part in _split_message(html_to_plain(chunk)):
                try:
                    resp = requests.post(url, timeout=15, data={
                        "chat_id": chat_id, "text": plain_part})
                    resp.raise_for_status()
                except Exception as exc:
                    ok = False
                    print(f"  [error] Telegram send failed: {exc}", file=sys.stderr)
    return ok, ("plain" if used_plain else "html")


def _item_is_chinese(item):
    """True when the source article is Chinese.

    Checked two ways because `lang` is not always populated (macro rows and
    older rows can lack it): the stored flag first, then the raw title, which is
    what actually decides whether the reader will land on text they can't read.
    """
    if str(item.get("lang") or "").lower() == "zh":
        return True
    raw = item.get("title_raw") or item.get("title") or ""
    return any("\u4e00" <= ch <= "\u9fff" for ch in raw)


def _translate_url(url):
    """Google Translate link for an article, matching the web page's link."""
    if not url:
        return ""
    return ("https://translate.google.com/translate?sl=auto&tl=en&u="
            + urllib.parse.quote(url, safe=""))


# ---------------------------------------------------------------------------
# Telegram HTML formatting
# ---------------------------------------------------------------------------
# Telegram auto-links a bare http(s) URL in plain text, so links worked before
# this - but a translate URL is ~150 characters and there is one per Chinese
# item, so a digest was mostly URL. HTML mode lets each link carry a short label
# instead.
#
# HTML rather than MarkdownV2 on purpose: HTML needs only three characters
# escaped (&, <, >), while MarkdownV2 requires escaping a long list of
# punctuation and rejects the ENTIRE message if one is missed. News titles are
# full of '&', '-' and '.', so MarkdownV2 would be a standing hazard.
TELEGRAM_PARSE_MODE = "HTML"


def _tg_esc(value):
    """Escape text for Telegram's HTML parse_mode. Order matters: & first."""
    return (str(value if value is not None else "")
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _tg_link(url, label):
    """An explicit clickable link with a short label."""
    href = _tg_esc(url).replace('"', "&quot;")
    return f'<a href="{href}">{_tg_esc(label)}</a>'


def _short_host(url):
    """Hostname for a link label, so the source is visible without the full URL."""
    try:
        host = urllib.parse.urlparse(url or "").hostname or ""
    except ValueError:
        host = ""
    return host[4:] if host.startswith("www.") else host


def html_to_plain(text):
    """Render an HTML digest as plain text.

    Used as a fallback if Telegram rejects the HTML: a bare URL is still
    auto-linked, so a formatting bug degrades the digest instead of stopping it.
    """
    text = re.sub(r'<a href="([^"]*)"[^>]*>(.*?)</a>', r"\2: \1", text, flags=re.S)
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def append_source_lines(lines, item, indent="    "):
    """The item's link, plus an English translation link for Chinese sources.

    The digest shows the AI's English title but links to the ORIGINAL page. For
    a Chinese source that drops the reader onto text they cannot read, which is
    what made the digest feel like a dead end. The web page already offers this
    translate link; the digest should not be worse than the web page.
    """
    url = (item.get("url") or "").strip()
    if not url:
        return
    host = _short_host(url)
    label = f"📄 {host}" if host else "📄 Read"
    parts = [_tg_link(url, label)]
    if _item_is_chinese(item):
        parts.append(_tg_link(_translate_url(url), "🔤 English"))
    lines.append(indent + " · ".join(parts))


def format_digest(filtered, ticker_count, stored_count=0, run_label=None,
                  web_url=""):
    if not filtered:
        return None
    # Name the run so it is obvious WHICH digest this is: the 09:15 ET read
    # (pre-open) or the 17:00 ET read (one hour after the close).
    suffix = f" · {run_label}" if run_label and run_label != "manual" else ""
    lines = [f"📰 Portfolio News Digest ({ticker_count} ticker(s)){_tg_esc(suffix)}", ""]
    for item in filtered:
        ticker = item.get("ticker", "")
        # Everything interpolated here is attacker-adjacent (it comes from
        # scraped pages), so it must be escaped for HTML parse_mode.
        title = _tg_esc(item.get("title_en") or item.get("title", ""))
        reason = _tg_esc(item.get("reason", ""))
        category = _tg_esc(item.get("category", ""))
        importance = item.get("importance")
        header = f"• [{_tg_esc(ticker)}] {title}"
        if category:
            header += f"  ({category})"
        if importance:
            header += f" ⭐{importance}"
        # One row per EVENT: say how many outlets carried it, so a merged story
        # still looks well-sourced instead of suspiciously thin.
        outlets = item.get("sources_count") or 1
        if outlets > 1:
            header += f" · {outlets} outlets"
        # Show the item's own publish date so anything stale is visible at a
        # glance (defense-in-depth against recycled old stories).
        pub = (item.get("published_at")
               or _normalize_pub(item.get("date", "")) or "")
        if pub:
            header += f" 📅{_tg_esc(pub[:10])}"
        lines.append(header)
        if reason:
            lines.append(f"    {reason}")
        if item.get("impact"):
            lines.append(f"    → {_tg_esc(item['impact'])}")
        append_source_lines(lines, item)
        lines.append("")
    if stored_count > 0:
        # A count with nowhere to go is a dead end: the archive is only useful
        # if it can be opened. Falls back to a plain count when no web view is
        # configured, rather than pointing at a local panel step.
        web = (web_url or "").strip().rstrip("/")
        if web:
            lines.append(f"…and {stored_count} more stored, not pushed. "
                         f"{_tg_link(web, 'Read them all →')}")
        else:
            lines.append(f"…and {stored_count} more item(s) stored (not pushed).")
    return "\n".join(lines)


def select_push_items(enriched, config, conn=None, now=None):
    """
    Decide which enriched items go to the Telegram digest.

    Gates, in order:
      1. drop same-batch duplicates (is_dup) and recycled events (is_known),
         and anything collapsed as a same-story copy from another source
         (`_superseded`) - all still stored for browsing;
      2. AGE GATE - an item published longer ago than push_max_age_hours is
         never pushed, whatever the AI scored it. This is the code-level
         version of "you already read this" (earnings results re-reported
         days later by another outlet). Regulatory items are exempt, because
         a penalty is news whenever it surfaces;
      3. REPEAT GATE - a candidate whose story was already pushed for this
         ticker inside the retention window is suppressed (`_repeat`), even
         if the AI did not notice;
      4. regulatory force-push: headlines matching penalty/regulatory keywords
         get boosted to >= 8 so they are never buried by generic scoring;
      5. importance floor (push_min_importance) + AI push veto;
      6. rank by importance (Chinese-language items tie-break higher), then
         allocate seats ROUND-ROBIN per ticker up to push_max_per_ticker, so
         one busy name can never take the whole digest while another name
         with real news gets nothing.

    Returns the pushed list (subset of enriched, in push order).
    """
    push_mode = config.get("push_mode", "all")  # "all" | "score"
    floor = _cfg_int(config, "push_min_importance", 5)
    min_score = _cfg_int(config, "push_min_score", 7)
    max_digest = _cfg_int(config, "max_digest_items", 10)
    max_per_ticker = max(1, _cfg_int(config, "push_max_per_ticker", 2))
    max_age = _cfg_int(config, "push_max_age_hours", PUSH_MAX_AGE_HOURS)
    event_window = _cfg_int(config, "event_repeat_window_days",
                            EVENT_REPEAT_WINDOW_DAYS)
    now = now or datetime.now(EASTERN)

    unique = [it for it in enriched
              if not it.get("is_dup") and not it.get("is_known")
              and not it.get("_superseded") and it.get("relevant") is not False
              and not it.get("_ai_unavailable")]

    # Regulatory force-push: subsidiary penalties / regulatory action is the
    # core alpha - a code-level override so it is never buried by 1-10 scoring.
    # Computed BEFORE the age gate because regulatory items are exempt from it.
    #
    # ACTION words only, matched against the RAW headline. The old pattern also
    # matched the AI's English translation and included bare topic words
    # (监管 "regulation", 调查 - which also means "survey", and regulat), so any
    # generic supervision story was forced to importance 8. Live example: a page
    # titled "ayondo - my Community, my social investment network" was boosted to
    # 8 and pushed because its translated title mentioned a fraud investigation.
    reg_pattern = re.compile(
        r"(行政处罚|处罚|罚款|没收|立案|被约谈|约谈|责令|整改|退市|摘牌|"
        r"监管函|警示函|违规|"
        r"\bdelist\w*|\bfines?\b|\bfined\b|\bpenalt\w*|\bfraud\b|\bindict\w*|"
        r"enforcement action)", re.IGNORECASE)
    for it in unique:
        if reg_pattern.search(str(it.get("title") or "")):
            it["_regulatory"] = True
            it["importance"] = max(it.get("importance") or 0, 8)
            if it.get("category") in (None, "", "other"):
                it["category"] = "regulatory"

    # (2) Age gate. An item with NO usable publish date cannot be checked for
    #     freshness at all - it may be years old (two such rows were pushed) - so
    #     it is stored but never pushed. Regulatory items keep their exemption,
    #     and rolling-window corporate-action/HK sources carry their own
    #     `_max_push_age_hours` ceiling ONLY for primary corporate events (or
    #     Substack deep dives, capped at 7d); non-primary commentary/screener
    #     pages stay capped at the standard 72h `max_age`.
    if max_age > 0:
        fresh = []
        for it in unique:
            age = _item_age_hours(it)
            if it.get("_regulatory"):
                fresh.append(it)
                continue
            if age is None:
                it["_undated"] = True
                continue
            override_age = int(it.get("_max_push_age_hours") or 0)
            if override_age > max_age:
                if is_primary_event(it):
                    item_limit = override_age
                elif str(it.get("source") or "") == "Substack":
                    item_limit = min(override_age, 7 * 24)
                else:
                    item_limit = max_age
            else:
                item_limit = max_age
            if age > item_limit:
                it["_too_old"] = True
                continue
            fresh.append(it)
        unique = fresh

    # (3) Repeat gate: has this STORY - or the corporate EVENT behind it -
    #     already been pushed for this ticker?
    #
    #     Regulatory items are exempt from the AGE gate (a penalty is news
    #     whenever it surfaces) but NOT from this one: the old exemption let the
    #     same regulatory-looking story be pushed run after run.
    if conn is not None:
        for it in unique:
            if _story_already_pushed(conn, it, now, event_window_days=event_window):
                it["_repeat"] = True
        unique = [it for it in unique if not it.get("_repeat")]

    # (5) Importance floor + AI veto: push=false is honored as a veto, and
    # nothing below the floor is pushed (kills low-score noise). Rejections are
    # MARKED so the run log can say why an item did not make it - the counters
    # used to omit the floor and seat drops entirely, which made "N stored"
    # unexplainable.
    thresh = max(floor, min_score) if push_mode == "score" else floor
    # Make the knob explicit in the run log: in the default "all" mode the
    # minimum-score setting does not apply, and a user who raised it was seeing
    # no effect and assuming the gate was broken.
    if push_mode == "score":
        print(f"  [push] mode=score: pushing importance >= {thresh} "
              f"(floor {floor}, min score {min_score}).")
    elif min_score > floor:
        print(f"  [push] mode=all: pushing importance >= {floor}; push_min_score "
              f"({min_score}) only applies in 'score' mode.")
    candidates = []
    for it in unique:
        # Primary-source events are never vetoed by the model. Measured
        # 2026-11-09, the AI had stored and then suppressed ALL of these:
        #   QFIN  "奇富科技：高盛持股1260.38万股，占比5.2%"   (a SC 13G)
        #   QFIN  "Qfin Holdings - SCHEDULE 13G filed 2026-11-09"
        #   YB    three Form 4s (VP, Director, COO)
        #   LU    a 6-K filed 2026-11-09
        # Its reason was "does not change company fundamentals" - which is the
        # wrong test for a $300M company, where a 5% holder, an insider filing
        # or a 6-K IS the news. Ownership and filing events are facts, not
        # opinions, so the model does not get to veto them.
        # The model may not both score an item 6+ AND veto it. A high
        # importance with push=false is self-contradictory, and in practice the
        # veto was killing exactly the substantive Chinese analysis a holder
        # wants: "陆控：消金业务提速但亏损未止，修复尚需等待盈利拐点" (6),
        # "陆金所控股续约关联担保 复牌后不确定性折价逐步回补" (6). Below 6 the
        # veto still stands, which is where the PR and listicle items sit.
        importance = it.get("importance") or 0
        if (not it.get("push", True) and not is_primary_event(it)
                and importance < VETO_MAX_IMPORTANCE):
            it["_vetoed"] = True
            continue
        if (it.get("importance") or 0) < thresh:
            it["_below_floor"] = True
            continue
        candidates.append(it)

    candidates.sort(
        key=lambda it: ((it.get("importance") or 0), 1 if it.get("lang") == "zh" else 0),
        reverse=True)

    # (6) Round-robin seat allocation. Within a ticker the order stays by
    # importance, but the digest alternates names so a single stock cannot
    # monopolise it.
    by_ticker = {}
    for it in candidates:
        by_ticker.setdefault(it.get("ticker", ""), []).append(it)
    order = sorted(by_ticker, key=lambda t: (-(by_ticker[t][0].get("importance") or 0), t))

    pushed = []
    counts = {}
    progressed = True
    while progressed and len(pushed) < max_digest:
        progressed = False
        for t in order:
            if len(pushed) >= max_digest:
                break
            if counts.get(t, 0) >= max_per_ticker:
                continue
            pool = by_ticker[t]
            while pool and pool[0] in pushed:
                pool.pop(0)
            if not pool:
                continue
            pushed.append(pool.pop(0))
            counts[t] = counts.get(t, 0) + 1
            progressed = True
    # Anything that was a candidate but found no seat (per-ticker cap or the
    # digest cap) is marked so the run log can account for it.
    seated = {id(it) for it in pushed}
    for it in candidates:
        if id(it) not in seated:
            it["_no_seat"] = True
    return pushed


def is_primary_event(item):
    """
    Is this a primary-source corporate fact rather than a write-up about one?

    Ownership filings (SC 13G/13D, Form 4, Form 144), periodic reports (6-K,
    8-K, 20-F), HKEX announcements, reverse splits/ADS ratio changes,
    buybacks/dividends, capital injections and regulatory actions are FACTS
    about the company. For a microcap they are frequently the only hard news in
    a month, so the model's "won't move the stock" veto must not apply to them.

    Monthly share-movement returns (月报表) are deliberately NOT included: they
    are routine paperwork with no information content for a holder.
    """
    title = str((item or {}).get("title") or "")
    if str((item or {}).get("source") or "") in ("SEC", "HKEX"):
        return True
    return bool(PRIMARY_EVENT_RE.search(title))


PRIMARY_EVENT_RE = re.compile(
    r"(?:\bSC\s+13[GD]\b|\b13[GD]\b|\bSCHEDULE\s+13|\bForm\s+(?:3|4|144)\b|"
    r"\b[68]-K\b|\b20-F\b|\b10-Q\b|insider\b|reverse\s+split|ADS\s+ratio|"
    r"持股|权益变动|增持|减持|回购|合股|拆股|并股|ADS比例|"
    r"分红|派息|股息|增资|配股|并购|收购|"
    r"处罚|罚单|罚款|被罚|行政处罚|立案|退市|私有化|停牌|复牌)", re.I)

# The floor at which the model's own push=false stops mattering. Set to the
# push floor (5): "push_mode: all" should mean all, and any item that survived
# the relevance, junk and freshness gates and was scored at/above 5 is sent.
# Raising from 4 -> 5 (measured 2026-12-01) dropped 7/8 score-4 retail filler /
# screener pushes while preserving every substantive score-5+ company item.
VETO_MAX_IMPORTANCE = 5


def push_decision_counts(enriched):
    """Per-reason counters for the 'why wasn't this pushed' run log."""
    counts = {"irrelevant": 0, "ai_unavailable": 0, "undated": 0, "too_old": 0,
              "repeat": 0, "event_repeat": 0, "same_story": 0, "dup": 0,
              "known": 0, "vetoed": 0, "below_floor": 0, "no_seat": 0}
    for it in enriched:
        if it.get("relevant") is False:
            counts["irrelevant"] += 1
        elif it.get("_ai_unavailable"):
            counts["ai_unavailable"] += 1
        elif it.get("_undated"):
            counts["undated"] += 1
        elif it.get("_too_old"):
            counts["too_old"] += 1
        elif it.get("_repeat"):
            counts["event_repeat" if it.get("_event_repeat") else "repeat"] += 1
        elif it.get("_superseded"):
            counts["same_story"] += 1
        elif it.get("is_dup"):
            counts["dup"] += 1
        elif it.get("is_known"):
            counts["known"] += 1
        elif it.get("_vetoed"):
            counts["vetoed"] += 1
        elif it.get("_below_floor"):
            counts["below_floor"] += 1
        elif it.get("_no_seat"):
            counts["no_seat"] += 1
    return {k: v for k, v in counts.items() if v}


# ---------------------------------------------------------------------------
# Schedule guard
# ---------------------------------------------------------------------------
# TWO runs a day (Mon-Fri), cutting free-tier API calls (Tavily, EXA, DeepSeek,
# Google News) by 33% while keeping the two highest-alpha windows:
#
#   Run 1  00:00 ET -> 04:00 UTC (EDT) / 05:00 UTC (EST)
#           = 12:00 / 13:00 Beijing, 05:00 / 06:00 Oslo. Reads the Chinese
#           morning AND US after-hours filings from the previous close, so an
#           item published at 09:00 Beijing does not wait for US open.
#   Run 2  09:15 ET (15 min before the 9:30 open) -> 13:15 / 14:15 UTC
#           = 21:15 / 22:15 Beijing - the end of the Chinese news day and the
#           US pre-market window (historically the #1 digest slot).
#
# (The old 17:00 ET / 06:00 Beijing slot was dropped: measured across 16 runs
# it went 11 consecutive nights empty and contributed mostly duplicate/noise
# items while consuming a full third of the API and Google News rate budget.)
#
# Both runs are deliberately OUTSIDE DeepSeek's peak-pricing windows
# (01:00-04:00 / 06:00-10:00 UTC Mon-Fri, when tokens cost DOUBLE). Verified for
# both DST seasons below (see _audit/test_schedule.py).
#
# cron fires at fixed UTC times and installs BOTH seasons' jobs (see
# setup_cloud.sh); the guard below makes the out-of-season job an instant no-op,
# so exactly two real runs happen per day.
SCHEDULE_RUN_TIMES = (dtime(0, 0), dtime(9, 15))
SCHEDULE_TOLERANCE_MIN = 5

# Label shown in the digest header so it is obvious WHICH run delivered it.
SCHEDULE_LABELS = {
    dtime(0, 0): "china-morning",
    dtime(9, 15): "pre-open",
}


def _schedule_delta_sec(now_et, target):
    """Shortest circular wall-clock distance (seconds) across midnight."""
    delta = abs((datetime.combine(now_et.date(), now_et.time())
                 - datetime.combine(now_et.date(), target)).total_seconds())
    return min(delta, 86400.0 - delta)


def _run_label(now_et):
    """'china-morning' / 'pre-open' for a scheduled run time, else 'manual'."""
    for target, label in SCHEDULE_LABELS.items():
        if _schedule_delta_sec(now_et, target) <= SCHEDULE_TOLERANCE_MIN * 60:
            return label
    return "manual"


def _schedule_guard(now_et):
    """Exit without doing any work unless now is close to a scheduled run time."""
    for target in SCHEDULE_RUN_TIMES:
        if _schedule_delta_sec(now_et, target) <= SCHEDULE_TOLERANCE_MIN * 60:
            return
    print(f"[{now_et.strftime('%Y-%m-%d %H:%M %Z')}] "
          f"Outside scheduled times (00:00 / 9:15 ET) - skipping.")
    sys.exit(0)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    # Parse --no-write FIRST so every mode below (including --rediscover)
    # respects it: no DB/lookup/history writes, no Telegram alerts, no
    # Tavily credit usage.
    #
    # --dry-run IMPLIES --no-write. They used to be independent, and that was a
    # trap: a "dry run" suppressed only the Telegram message, while every
    # database write is gated on NO_WRITE. So `--force --dry-run` (which the
    # installer ran on every deploy) marked the items it WOULD have sent as
    # pushed=1, wrote them into the repeat/event ledger and spent API credits -
    # without sending anything, permanently swallowing that window of news.
    # "Dry" must mean "changes nothing", so it now does.
    global NO_WRITE
    NO_WRITE = ("--no-write" in sys.argv) or ("--dry-run" in sys.argv)

    # --lookback-hours=N (see BACKFILL_HOURS): read the last N hours from every
    # source instead of the per-source delta. Used to test what the reader
    # "would have received" over a window.
    global BACKFILL_HOURS
    for _a in sys.argv:
        if _a.startswith("--lookback-hours="):
            try:
                BACKFILL_HOURS = max(0.0, float(_a.split("=", 1)[1]))
            except (TypeError, ValueError):
                print(f"  [warn] bad --lookback-hours value: {_a!r} (ignored)",
                      file=sys.stderr)
                BACKFILL_HOURS = 0.0
    if BACKFILL_HOURS:
        print(f"[lookback] reading the last {BACKFILL_HOURS:g} h from every "
              f"source (per-source deltas ignored for this run)")

    # ---- CLI modes first (never blocked by the schedule guard) ----
    # Match the PREFIX for modes that can carry a value (--purge-junk=3,
    # --rediscover=LU): an exact `"--mode" in sys.argv` test is False for
    # "--mode=value", which silently ran the normal pipeline instead.
    if any(a == "--purge-junk-domains" or a.startswith("--purge-junk-domains=")
           for a in sys.argv):
        # One-time cleanup of rows whose URL is a content farm / disposable spam
        # host. The gate in is_junk_host() only stops NEW junk, so everything
        # fetched before it existed is still in the DB (145 rows, 12%, when this
        # was written - some of them already pushed to Telegram).
        #
        # NOTE: this scans the REAL database file read-only rather than going
        # through _db(). Under --no-write, _db() returns an empty :memory:
        # database, so a "dry run" through it would cheerfully report "no junk
        # found" no matter what the real DB contains - exactly the wrong answer
        # from a safety check. --dry-run always means "list, change nothing".
        try:
            scan = sqlite3.connect(f"file:{DB_FILE}?mode=ro", uri=True, timeout=30)
            # Match on the URL, not on a pre-stripped host: is_junk_host() runs
            # its own _host_of(), so handing it a bare host re-parsed it as a
            # path and matched nothing.
            victims = [(r[0], r[1], r[2], _host_of(r[3]), r[4]) for r in scan.execute(
                "SELECT id, ticker, source, url, pushed FROM news")
                if is_junk_host(r[3])]
            scan.close()
        except sqlite3.Error as exc:
            print(f"  [purge-domains] cannot read {DB_FILE}: {exc}")
            sys.exit(1)
        if not victims:
            print("  [purge-domains] no junk-domain rows found - nothing to do.")
            sys.exit(0)
        counts = {}
        for _, _, _, host, pushed in victims:
            counts[(host, pushed)] = counts.get((host, pushed), 0) + 1
        print(f"  [purge-domains] {len(victims)} row(s) on junk domains:")
        for (host, pushed), n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"    {'PUSHED' if pushed else '      '}  {host:40} {n}")
        if NO_WRITE:
            print("  [purge-domains] --no-write/--dry-run: listed only, "
                  "nothing deleted.")
            sys.exit(0)
        conn = _db()
        conn.executemany("DELETE FROM news WHERE id=?",
                         [(v[0],) for v in victims])
        conn.commit()
        conn.close()
        print(f"  [purge-domains] deleted {len(victims)} row(s).")
        sys.exit(0)

    if any(a == "--purge-duplicates" or a.startswith("--purge-duplicates=")
           for a in sys.argv):
        # Remove same-story copies from the STORED news (the browse view), which
        # the strict live gate deliberately lets through so it never risks a
        # digest seat. Keeps the best copy of each story; never deletes a row
        # that was pushed.
        #
        # Scans the REAL database read-only under --no-write, because _db()
        # would hand back an empty in-memory one and report "nothing to do".
        ticker_arg = None
        for a in sys.argv:
            if a.startswith("--purge-duplicates"):
                parts = a.split("=", 1)
                if len(parts) == 2 and parts[1].strip():
                    ticker_arg = parts[1].strip().upper()
        if NO_WRITE:
            scan = _readonly_db()
            removed, groups = purge_duplicates(scan, ticker=ticker_arg, dry_run=True)
            scan.close()
            _print_duplicate_groups(groups, removed, dry_run=True)
            print("  [purge-dups] --no-write/--dry-run: listed only, nothing deleted.")
            sys.exit(0)
        conn = _db()
        removed, groups = purge_duplicates(conn, ticker=ticker_arg, dry_run=False)
        conn.close()
        _print_duplicate_groups(groups, removed, dry_run=False)
        sys.exit(0)

    if "--purge-unconfigured" in sys.argv:
        # "I removed a stock from the watchlist - get it off my page." The
        # updater now does this automatically at the start of every run; the flag
        # exists so it can be previewed and done NOW, without waiting for the next
        # scheduled run (the web sync alone cannot clean news.db).
        config = load_config()
        tickers = [t.strip().upper() for t in config.get("tickers", []) if t.strip()]
        dry = "--dry-run" in sys.argv or NO_WRITE
        conn = _readonly_db() if dry else _db()
        removed = prune_unconfigured_tickers(conn, tickers, dry_run=dry)
        conn.close()
        stale_lookup = prune_unconfigured_lookup(tickers, dry_run=dry)
        if not removed and not stale_lookup:
            print("  [purge] every stored row belongs to a configured ticker - "
                  "nothing to remove.")
            sys.exit(0)
        verb = "would remove" if dry else "removed"
        if removed:
            print(f"  [purge] {verb} {sum(removed.values())} row(s) for "
                  f"{len(removed)} ticker(s) no longer in the watchlist:")
            for t, n in sorted(removed.items()):
                print(f"    {t}: {n} row(s)")
        if stale_lookup:
            print(f"  [purge] {verb} {len(stale_lookup)} company-lookup "
                  f"entr(y/ies): " + ", ".join(stale_lookup))
        if dry:
            print("  [purge] PREVIEW - nothing deleted (drop --dry-run to do it).")
        else:
            print("  [purge] run the web sync so the hosted page drops them too:\n"
                  "    python3 news_web.py --sync-firebase --project=YOUR-PROJECT-ID")
        sys.exit(0)

    if any(a == "--purge-junk" or a.startswith("--purge-junk=") for a in sys.argv):
        # Archive clean-up. Run this after a filter fix: age-based pruning keeps
        # rows for 21 days, so everything the OLD gates let through would linger
        # for weeks - and a junk row the old gate scored 7-8 looked legitimate.
        #
        # FOUR rules, and the last three deliberately ignore `pushed`: a delivered
        # claim-farming alert or a "Stock Price, News, Quote & History" page is
        # still junk, and the user asked for it gone from the browse view. The
        # dedup memory (seen / pushed_stories) is untouched, so nothing comes back.
        #   1. never-pushed rows scored at or below the junk bar
        #   2. MACRO rows that no longer pass the macro/sector gate
        #   3. claim-farming / quote-page filler (JUNK_CONTENT_PATTERNS)
        #   4. per-ticker rows the CURRENT relevance gate rejects
        threshold, preview = 2, False
        for a in sys.argv:
            if a.startswith("--purge-junk"):
                parts = a.split("=", 1)
                if len(parts) == 2 and parts[1].strip().isdigit():
                    threshold = int(parts[1].strip())
                elif len(parts) == 2 and parts[1].strip() in ("preview", "dry-run"):
                    preview = True
        if NO_WRITE and not preview:
            print("  [purge] --no-write set - nothing deleted.")
            sys.exit(0)
        conn = _readonly_db() if preview else _db()
        rules = {"low_score": set(), "off_topic_macro": set(),
                 "junk_content": set(), "unrelated": set()}
        cfg = load_config()
        sec = load_secrets()
        macro_extra = [str(k) for k in (cfg.get("macro_keywords") or []) if str(k).strip()]
        eff_cache = {}
        res_cache = {}
        for rid, tk, src, raw, en, snippet, imp, pushed in conn.execute(
                "SELECT id, ticker, source, title_raw, title_en, snippet, "
                "importance, pushed FROM news").fetchall():
            title = f"{raw or ''} {en or ''}".strip()
            text = f"{title} {snippet or ''}"
            if (src or "") not in ("SEC", "HKEX") and is_junk_content(title):
                rules["junk_content"].add(rid)
                continue
            tku = (tk or "").upper()
            if tku == "MACRO":
                if not (wants_macro_tier(text, extra=macro_extra)
                        or is_sector_regulation(text)):
                    rules["off_topic_macro"].add(rid)
                continue
            base_tk = tku.split("~", 1)[0]
            if base_tk not in eff_cache:
                try:
                    eff_cache[base_tk] = ensure_company_meta(
                        base_tk, cfg, sec, persist=False, allow_discovery=False)
                except Exception:
                    eff_cache[base_tk] = (cfg.get("ticker_meta") or {}).get(base_tk) or {}
                res_cache[base_tk] = (resolve_relevance(eff_cache[base_tk])
                                      if eff_cache[base_tk] else None)
            meta = eff_cache.get(base_tk)
            resolved = res_cache.get(base_tk)
            # The relevance rule only removes rows that were NEVER delivered.
            # Re-checking the gate can disagree with the judgement the run made
            # at the time (a peer's news, a parent-group entity), and deleting
            # something the user actually received is the one irreversible
            # mistake here. Junk content and off-topic macro are different: those
            # are junk whether or not they were sent.
            if meta and resolved and not pushed and passes_relevance(
                    {"ticker": base_tk, "source": src or "",
                     "title": raw or "", "snippet": snippet or ""},
                    meta, resolved) == "unrelated":
                rules["unrelated"].add(rid)
            elif not pushed and imp is not None and imp <= threshold:
                rules["low_score"].add(rid)
        victims = sorted(set().union(*rules.values()))
        if preview:
            print(f"  [purge] PREVIEW - nothing deleted. {len(victims)} of the "
                  f"stored rows would go:")
            for name, ids in rules.items():
                print(f"    {name:18} {len(ids):4} row(s)")
                for rid in sorted(ids)[:3]:
                    row = conn.execute("SELECT ticker, title_raw, pushed FROM news "
                                       "WHERE id=?", (rid,)).fetchone()
                    if row:
                        print(f"        [{row[0]}] {'pushed' if row[2] else 'stored'} "
                              f"{(row[1] or '')[:60]}")
            conn.close()
            sys.exit(0)
        for i in range(0, len(victims), 200):
            chunk = victims[i:i + 200]
            conn.execute("DELETE FROM news WHERE id IN (%s)"
                         % ",".join("?" * len(chunk)), chunk)
        conn.commit()
        conn.close()
        print(f"  [purge] removed {len(victims)} row(s): "
              f"{len(rules['low_score'])} low-score, "
              f"{len(rules['off_topic_macro'])} off-topic MACRO, "
              f"{len(rules['junk_content'])} claim-farming/quote-page, "
              f"{len(rules['unrelated'])} unrelated-to-the-company.")
        sys.exit(0)

    if any(a.startswith("--regroup-events") for a in sys.argv):
        # ONE-OFF archive tidy: ask the AI which stored rows are the same event
        # and keep one row per event. The archive predates the one-row-per-event
        # pipeline, so an announcement stored from 12 outlets is still 12 rows -
        # and no mechanical rule merges them safely (see regroup_events).
        ticker_arg = None
        for a in sys.argv:
            if a.startswith("--regroup-events"):
                parts = a.split("=", 1)
                if len(parts) == 2 and parts[1].strip():
                    ticker_arg = parts[1].strip().upper()
        dry = "--dry-run" in sys.argv or NO_WRITE
        config, secrets = load_config(), load_secrets()
        conn = _readonly_db() if dry else _db()
        groups, victims, err = regroup_events(conn, ticker=ticker_arg, dry_run=True,
                                              config=config, secrets=secrets)
        if err:
            print(f"  [regroup] {err}")
        verb = "would remove" if dry else "removing"
        print(f"  [regroup] {len(groups)} event group(s); {verb} {len(victims)} row(s).")
        for g in groups[:25]:
            k = g["keeper"]
            print(f"    keep [{'P' if k[4] else ' '}] ⭐{k[3]} {(k[2] or '')[:72]}")
            for v in g["victims"]:
                print(f"    drop [{'P' if v[4] else ' '}] ⭐{v[3]} {(v[2] or '')[:72]}")
        if len(groups) > 25:
            print(f"    ... and {len(groups) - 25} more group(s)")
        if not dry and victims:
            conn.executemany("DELETE FROM news WHERE id=?", [(v[0],) for v in victims])
            conn.commit()
        # Stable machine-readable line for the panel (it sizes the job with a dry
        # run and asks before deleting anything).
        print(f"  [regroup] GROUPS={len(groups)} ROWS={len(victims)}")
        conn.close()
        sys.exit(0)

    if any(a == "--rediscover" or a.startswith("--rediscover=") for a in sys.argv):
        ticker_arg = None
        for a in sys.argv:
            if a.startswith("--rediscover"):
                parts = a.split("=", 1)
                if len(parts) == 2 and parts[1].strip():
                    ticker_arg = parts[1].strip().upper()
        config = load_config()
        secrets = load_secrets()
        tickers = [t.strip().upper() for t in config.get("tickers", []) if t.strip()]
        if ticker_arg:
            tickers = [t for t in tickers if t == ticker_arg]
        print(f"  [rediscover] forcing company discovery for {len(tickers)} ticker(s)...")
        for t in tickers:
            ensure_company_meta(t, config, secrets, force=True)
        print("  [rediscover] done.")
        sys.exit(0)

    #   --adhoc-scan=TICKER[:DAYS]   one-off deep search + sentiment analysis for
    #                                ANY ticker. Reads only: no news.db, no
    #                                company_lookup.json, no usage counters, no
    #                                Telegram. Prints one JSON object.
    if any(a.startswith("--adhoc-scan") for a in sys.argv):
        arg = ""
        for a in sys.argv:
            if a.startswith("--adhoc-scan="):
                arg = a.split("=", 1)[1].strip()
        ticker, days = arg, ADHOC_DEFAULT_DAYS
        if ":" in arg:
            ticker, _, d = arg.partition(":")
            try:
                days = max(7, min(365, int(d.strip() or ADHOC_DEFAULT_DAYS)))
            except ValueError:
                days = ADHOC_DEFAULT_DAYS
        config = load_config()
        secrets = load_secrets()
        # The scan prints progress; keep stdout clean for the JSON result.
        import contextlib
        import io as _io
        buf = _io.StringIO()
        with contextlib.redirect_stdout(buf):
            res = adhoc_scan(ticker, config, secrets, days=days)
            res["log"] = buf.getvalue().strip().splitlines()[-20:]
        print(json.dumps(res, ensure_ascii=False))
        sys.exit(0 if res.get("ok") else 1)

    if "--dump-lookup" in sys.argv:
        print(json.dumps(load_lookup(), ensure_ascii=False, indent=1))
        sys.exit(0)

    #   --dump-effective-meta   what the updater ACTUALLY searches with, per
    #                           ticker (config merged over the discovered
    #                           lookup, plus the ranked term lists). The panel
    #                           uses this to seed the names editor, so the user
    #                           sees the real picture instead of only their own
    #                           config.
    if "--dump-effective-meta" in sys.argv:
        config = load_config()
        secrets = load_secrets()
        out = {}
        # ensure_company_meta() chatters on stdout ("[lookup] CAAS: from
        # lookup..."), and this mode's whole output must be ONE JSON object for
        # the panel to parse. Swallow anything printed while building it.
        import contextlib
        import io as _io
        buf = _io.StringIO()
        with contextlib.redirect_stdout(buf):
            tickers = [str(x).strip().upper() for x in config.get("tickers", [])
                       if str(x).strip()]
            for t in tickers:
                try:
                    # persist=False + allow_discovery=False: introspection must
                    # not write company_lookup.json, and must never spend EXA /
                    # Tavily credits or AI calls (the panel calls this whenever
                    # the Configuration tab is opened).
                    meta = ensure_company_meta(t, config, secrets, persist=False,
                                               allow_discovery=False)
                except Exception as exc:
                    out[t] = {"error": str(exc)}
                    continue
                out[t] = {
                    "name_zh": meta.get("name_zh") or "",
                    "name_en": meta.get("name_en") or "",
                    "aliases_zh": list(meta.get("aliases_zh") or []),
                    "aliases_en": list(meta.get("aliases_en") or []),
                    "subsidiaries_zh": list(meta.get("subsidiaries_zh") or []),
                    "subsidiaries_other": list(meta.get("subsidiaries_other") or []),
                    "keywords": list(meta.get("keywords") or []),
                    "website": meta.get("website") or "",
                    "hk_code": meta.get("hk_code") or "",
                    # The terms actually used for searching, in ranked order.
                    "search_terms_zh": build_zh_terms(meta),
                    "search_terms_en": build_en_terms(meta),
                    # Which keys the user's own config provides (editable).
                    "from_config": sorted((config.get("ticker_meta") or {}).get(t, {}).keys()),
                }
        print(json.dumps(out, ensure_ascii=False))
        sys.exit(0)

    #   --purge-macro-noise      delete stored macro chatter + unscored leftovers
    #   --purge-macro-noise-dry  report what it would delete, change nothing
    # NOTE: do NOT combine this with --no-write: that swaps the session onto an
    # in-memory database (by design), so there is nothing to scan or delete.
    if "--purge-macro-noise" in sys.argv or "--purge-macro-noise-dry" in sys.argv:
        dry = ("--purge-macro-noise-dry" in sys.argv) or NO_WRITE
        if dry and not os.path.exists(DB_FILE):
            print(json.dumps({"ok": True, "deleted": 0, "scanned": 0,
                              "dry_run": True}, ensure_ascii=False))
            sys.exit(0)
        conn = _readonly_db() if dry else _db()
        deleted, scanned = purge_macro_noise(conn, dry_run=dry)
        conn.close()
        print(json.dumps({"ok": True, "deleted": deleted, "scanned": scanned,
                          "dry_run": dry}, ensure_ascii=False))
        sys.exit(0)

    # ---- translate stored headlines (panel button / backfill) ----
    #   --translate              translate untranslated stored rows (up to 200)
    #   --translate=50           ... a specific number of rows
    #   --translate-pushed       only rows that were pushed to Telegram
    #   --translate=LX           ... only one ticker (implies pushed_only=False)
    #   --translate-texts=FILE   translate the strings in a JSON file and print
    #                            them (used by the panel's per-row EN button;
    #                            reads/writes no database at all)
    if any(a.startswith("--translate-texts=") for a in sys.argv):
        path = next(a.split("=", 1)[1] for a in sys.argv
                    if a.startswith("--translate-texts="))
        config = load_config()
        secrets = load_secrets()
        try:
            with open(path, "r", encoding="utf-8") as fh:
                texts = json.load(fh).get("texts") or []
        except Exception as exc:
            print(json.dumps({"ok": False, "error": f"could not read {path}: {exc}"}))
            sys.exit(1)
        translations = translate_titles([str(t) for t in texts], config, secrets)
        print(json.dumps({"ok": True, "translations": translations},
                         ensure_ascii=False))
        sys.exit(0)

    if any(a == "--translate" or a.startswith("--translate") for a in sys.argv):
        limit, ticker_arg, pushed_only = 200, None, False
        for a in sys.argv:
            if a.startswith("--translate="):
                v = a.split("=", 1)[1].strip()
                if v.isdigit():
                    limit = max(1, int(v))
                elif v:
                    ticker_arg = v.upper()
            elif a == "--translate-pushed":
                pushed_only = True
        config = load_config()
        secrets = load_secrets()
        if NO_WRITE and not os.path.exists(DB_FILE):
            print(json.dumps({"ok": True, "translated": 0, "considered": 0,
                              "pushed_only": pushed_only, "ticker": ticker_arg},
                             ensure_ascii=False))
            sys.exit(0)
        conn = _readonly_db() if NO_WRITE else _db()
        n, considered = translate_stored_news(
            conn, config, secrets, limit=limit, pushed_only=pushed_only,
            ticker=ticker_arg, dry_run=NO_WRITE)
        conn.close()
        print(json.dumps({"ok": True, "translated": n, "considered": considered,
                          "pushed_only": pushed_only, "ticker": ticker_arg},
                         ensure_ascii=False))
        sys.exit(0)

    if "--dump-usage" in sys.argv:
        print(json.dumps({"tavily": tavily_usage_today(), "exa": exa_usage_today(),
                          "deepseek": deepseek_usage_today()},
                         ensure_ascii=False))
        sys.exit(0)

    if any(a == "--dump-news" or a.startswith("--dump-news=") for a in sys.argv):
        ticker_arg = None
        for a in sys.argv:
            if a.startswith("--dump-news"):
                parts = a.split("=", 1)
                if len(parts) == 2 and parts[1].strip():
                    ticker_arg = parts[1].strip().upper()
        if NO_WRITE and not os.path.exists(DB_FILE):
            print("[]")
            sys.exit(0)
        conn = _readonly_db() if NO_WRITE else _db()
        print(json.dumps(list_news(conn, ticker=ticker_arg), ensure_ascii=False))
        conn.close()
        sys.exit(0)

    # ---- delete stored news (panel's per-row ✕ button) ----
    #   --delete-news=TICKER|SOURCE|ITEM_HASH          delete one stored row
    #   --delete-news-pushed=TICKER|SOURCE|ITEM_HASH   ... and forget it was
    #                                                  ever pushed
    # The `-pushed` form also clears the repeat/event ledger entry, so a story
    # the user deliberately removed can reach them again if it is re-reported.
    # The plain form keeps the dedup memory (delete from the browser view only).
    # NOTE: these modes are always passed WITH a value (--delete-news=A|B|C), so
    # match the prefix, not the bare flag: `"--delete-news" in sys.argv` is
    # False for `--delete-news=...` and the mode would silently fall through to
    # the schedule guard.
    if any(a == "--delete-news" or a.startswith("--delete-news=")
           or a.startswith("--delete-news-pushed=") for a in sys.argv):
        arg, keep_ledger = "", True
        for a in sys.argv:
            if a.startswith("--delete-news-pushed="):
                arg, keep_ledger = a.split("=", 1)[1], False
            elif a.startswith("--delete-news="):
                arg = a.split("=", 1)[1]
        parts = (arg or "").split("|")
        if len(parts) != 3 or not parts[0].strip() or not parts[2].strip():
            print(json.dumps({"ok": False,
                              "error": "expected TICKER|SOURCE|ITEM_HASH"}))
            sys.exit(1)
        ticker, source, item_hash = (parts[0].strip().upper(), parts[1].strip(),
                                     parts[2].strip())
        if NO_WRITE:
            print(json.dumps({"ok": False, "error": "--no-write set"}))
            sys.exit(1)
        conn = _db()
        res = delete_news_item(conn, ticker, source=source, item_hash=item_hash,
                               keep_ledger=keep_ledger)
        conn.close()
        print(json.dumps({"ok": res["deleted"] > 0, "ticker": ticker,
                          "source": source, "deleted": res["deleted"],
                          "ledger_removed": res["ledger_removed"]},
                         ensure_ascii=False))
        sys.exit(0 if res["deleted"] else 1)

    dry_run = ("--dry-run" in sys.argv) or NO_WRITE
    snapshot = "--snapshot" in sys.argv  # manual run: always deliver (current picture)

    # One run at a time: cron and the panel's "Run now" can otherwise overlap,
    # which risks a duplicate Telegram digest. Taken AFTER the CLI modes (those
    # are quick and single-purpose) and before any fetching.
    lock_state, run_lock = acquire_run_lock()
    if lock_state == "busy":
        print("  Another news_updater run is already in progress - exiting so it "
              "is not disturbed (prevents a duplicate digest).")
        sys.exit(0)

    start_time = datetime.now(EASTERN)
    run_start = start_time.strftime("%Y-%m-%d %H:%M:%S")

    if "--force" not in sys.argv:
        _schedule_guard(start_time)

    record = {
        "timestamp": start_time.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "status": "ran",
        "tickers_checked": 0,
        "new_items": 0,
        "sent_items": 0,
        "duration_sec": None,
        "error": None,
    }
    # Publish the run's progress for the top-level crash handler (see the bottom
    # of this file), so a crash records how far the run got rather than zeros.
    global _RUN_START, _RUN_RECORD
    _RUN_START = start_time
    _RUN_RECORD = record

    config = load_config()
    if not config:
        if os.path.exists(CONFIG_FILE):
            # The file is THERE; it just could not be parsed (a BOM, a trailing
            # comma, a half-written edit). Saying "not found" sent the user
            # looking in the wrong place.
            print("config_local.json exists but could not be read - fix the JSON "
                  "or encoding error reported above.")
            record["status"] = "error"
            record["error"] = "config_local.json is unreadable (invalid JSON/encoding)."
        else:
            print("No config_local.json found.")
            record["status"] = "error"; record["error"] = "No config."
        append_run_record(record); return

    enabled = config.get("enabled", False)
    if not enabled:
        print("News updater is DISABLED.")
        record["status"] = "disabled"
        append_run_record(record); return

    tickers = [t.strip().upper() for t in config.get("tickers", []) if t.strip()]
    if not tickers:
        print("No tickers configured.")
        record["status"] = "error"; record["error"] = "No tickers."
        append_run_record(record); return

    if sec_validate_due():
        validate_sec_tickers(tickers)
        if not NO_WRITE:
            _write_json(SEC_VALIDATE_FILE, {"last": start_time.strftime("%Y-%m-%d")})
    else:
        print("  [sec] coverage check skipped (ran within the last 7 days).")

    secrets = load_secrets()
    token = secrets.get("telegram_bot_token", "")
    chat_id = secrets.get("telegram_chat_id", "")

    # Global retention settings (rolling cleanup).
    global NEWS_RETENTION_DAYS, SEEN_RETENTION_DAYS
    NEWS_RETENTION_DAYS = max(1, _cfg_int(config, "news_retention_days", NEWS_RETENTION_DAYS))
    SEEN_RETENTION_DAYS = max(NEWS_RETENTION_DAYS, _cfg_int(config, "seen_retention_days", SEEN_RETENTION_DAYS))

    conn = _db()
    stale_tickers = prune_unconfigured_tickers(conn, tickers)
    if stale_tickers:
        print(f"  [db] removed {sum(stale_tickers.values())} row(s) for "
              f"ticker(s) no longer configured: "
              + ", ".join(sorted(stale_tickers)) + ".")
    stale_lookup = prune_unconfigured_lookup(tickers)
    if stale_lookup:
        print(f"  [lookup] dropped {len(stale_lookup)} ticker(s) no longer "
              f"configured: " + ", ".join(stale_lookup) + ".")
    pruned, vacuumed = prune_db(conn, config=config)
    if pruned:
        print(f"  [db] rolling cleanup removed {pruned} old row(s) "
              f"(news > {NEWS_RETENTION_DAYS}d, hashes > {SEEN_RETENTION_DAYS}d).")
    if vacuumed:
        print("  [db] VACUUM ran (DB file shrank).")
    # Staging housekeeping: recover a run that died between staging and
    # promotion (its items are already marked `seen`, so they would vanish
    # otherwise), then drop the temporary rows the rolling cleanup owes.
    promote_stale_staging(conn, current_run_id=run_start)
    stale = prune_staging(conn)
    if stale:
        print(f"  [staging] pruned {stale} temporary row(s).")

    all_new = []

    # Recovery pass FIRST (before any fetching): re-queue rows that a previous
    # run stored but never analyzed/pushed (crash between the fetch loop and
    # the AI/push stage - the mark-seen-before-push gap). They flow through
    # the normal AI analysis, floor, veto and caps below like fresh items.
    rescued = rescue_orphans(conn, config)
    rescued_macro = [it for it in rescued
                     if (it.get("ticker") or "").upper() in PSEUDO_TICKERS]
    rescued_stock = [it for it in rescued
                     if (it.get("ticker") or "").upper() not in PSEUDO_TICKERS]
    if rescued_stock:
        all_new.extend(rescued_stock)
    if rescued:
        record["rescued_items"] = len(rescued)
        print(f"  [recovery] re-queued {len(rescued)} unanalyzed item(s) from "
              f"a previous interrupted run.")

    record["tickers_checked"] = len(tickers)

    initial_hours = _cfg_int(config, "initial_lookback_hours", 24)
    # Hard freshness backstop window (see MAX_NEWS_AGE_HOURS): any ingested
    # item whose publish time is older than this many hours is dropped no
    # matter what its source claimed. Configurable via config_local.json
    # ("max_news_age_hours"); 0 disables the backstop entirely.
    max_news_age_hours = _cfg_int(config, "max_news_age_hours", MAX_NEWS_AGE_HOURS)
    # ET wall-clock string used for the per-source last_fetched deltas.
    now_utc_str = datetime.now(EASTERN).strftime("%Y-%m-%d %H:%M:%S")
    sources_cfg = config.get("sources", {})
    # The effective per-ticker profiles (company_lookup.json + config
    # overrides); also passed to the AI so it knows the Chinese names.
    effective_meta = {}

    def src_on(key):
        return sources_cfg.get(key, True)

    print(f"[{start_time.strftime('%Y-%m-%d %H:%M %Z')}] Checking {len(tickers)} "
          f"ticker(s) for new news (sources: SEC, HKEX, YahooFinance, "
          f"SeekingAlpha, Substack, GoogleNews, GoogleNewsZH, GoogleNewsSite, "
          f"Eastmoney, Guba, Eastmoney724, Sina724, Baidu, Tavily, "
          f"DeepSeekSearch, RSS)...")

    # Global Chinese fast-news wires - ONE fetch per wire per run, shared by
    # all tickers (filtered per ticker by its Chinese terms inside the loop).
    wire_cache = {}
    if src_on("eastmoney_724"):
        wire_cache["Eastmoney724"] = fetch_eastmoney_724()
    if src_on("sina_724"):
        wire_cache["Sina724"] = fetch_sina_724()
    # Portfolio-wide Substack RSS feeds (config["substack_feeds"]): fetched
    # ONCE per run and strictly matched against each ticker inside the loop, so
    # following China-ADR Substack authors adds zero noise for unrelated posts.
    substack_feed_cache = []
    if src_on("substack"):
        for feed_url in (config.get("substack_feeds") or []):
            u = str(feed_url or "").strip()
            if not u:
                continue
            res = fetch_rss(u, "PORTFOLIO", None, source="Substack", lang="en")
            if res:
                substack_feed_cache.extend(res)
    # Extra user keywords for the macro gate (config macro_keywords).
    macro_extra = [str(k) for k in (config.get("macro_keywords") or []) if str(k).strip()]
    # Per-ticker sector_watch candidates + drop counters for the run log.
    sector_report = {}
    dropped_report = {}
    # Per-source fetched/kept counts, persisted with the run so a source that has
    # gone quiet is visible instead of looking like a quiet news day.
    source_stats = {}

    # Rotate ticker processing order deterministically per run so the last
    # tickers in the list are not permanently disadvantaged if Google News
    # rate-limits late in a run.
    run_tickers = list(tickers)
    if len(run_tickers) > 1:
        rot = (start_time.timetuple().tm_yday + start_time.hour) % len(run_tickers)
        run_tickers = run_tickers[rot:] + run_tickers[:rot]

    for ticker in run_tickers:
        # The lookup step: pull the company profile (Chinese name, aliases,
        # subsidiaries like 分期乐/Fenqile) - discovering + populating the
        # lookup file if this ticker is new or stale. Isolated so one
        # ticker's lookup failure (network, AI, disk) never kills the run.
        try:
            meta = ensure_company_meta(ticker, config, secrets)
        except Exception as exc:
            print(f"  [error] company lookup for {ticker} failed: {exc}",
                  file=sys.stderr)
            continue
        effective_meta[ticker] = meta
        zh_terms = build_zh_terms(meta)
        en_terms = build_en_terms(meta)
        if zh_terms:
            print(f"  {ticker}: Chinese search terms -> {' / '.join(zh_terms)}")
        if en_terms:
            print(f"  {ticker}: EN subsidiary terms -> {' / '.join(en_terms)}")
        if not zh_terms and (src_on("google_news_zh") or src_on("eastmoney")
                             or src_on("baidu") or src_on("tavily")):
            print(f"  {ticker}: no Chinese name found - Chinese sources skipped. "
                  f"(add name_zh/aliases_zh/subsidiaries_zh to config_local.json)")

        # ---- relevance + quality context for THIS ticker ----
        relevance_resolved = resolve_relevance(meta)
        site_domains = relevance_resolved["domains"]
        sector_watch = bool(config.get("sector_watch", SECTOR_WATCH_DEFAULT))
        _sector_items = []
        sector_report[ticker] = _sector_items
        ingest_report = {}
        dropped_report[ticker] = ingest_report

        def src_status(key, strict=True, note=""):
            """
            The relevance policy for one source. 'strict' means: an item from
            this source must really mention the company to be kept (sector
            news is dropped, or routed to sector_watch when that tier is on).
            Sources whose query is already company-specific are not strict.
            """
            return {"status": "strict" if strict else "warn", "note": note}

        def fetch_source(source, fetch_fn, status, since_override=None,
                         max_age_hours_override=None, max_push_age_hours=None):
            """
            Fetch one source and fold it through the shared ingest gate.

            `since_override` is for the rolling-window sources (corporate
            actions, HK filings): they deliberately look back 2-3 weeks on
            every run instead of at the last-fetch delta, because an
            announcement is made ONCE and is not re-published.
            `max_age_hours_override` and `max_push_age_hours` lift the 96h/72h
            defaults for those rolling sources so paid/primary finds inside
            their window are not discarded downstream.
            """
            last = get_last_fetched(conn, ticker, source)
            if BACKFILL_HOURS:
                # --lookback-hours: one window for every source, so the run
                # answers "what was published in the last N hours" rather than
                # "what appeared since the previous run".
                since_dt = datetime.now(EASTERN) - timedelta(hours=BACKFILL_HOURS)
            else:
                since_dt = since_override or (
                    datetime.strptime(last, "%Y-%m-%d %H:%M:%S").replace(tzinfo=EASTERN)
                    if last else datetime.now(EASTERN) - timedelta(hours=initial_hours))
                # OVERLAP the previous window. Without this the delta is a
                # closed interval [last run, now], and an article published five
                # minutes before a run but not yet indexed by the source falls
                # between the two windows for ever. Measured 2026-11-20: Lufax's
                # "平安数字银行再获陆金所增资5亿元" was published 09:10 ET, the
                # 09:15 run could not see it yet, and the 17:00 run's window
                # started at 09:15 - so the item was dated before the window and
                # dropped as older_than_delta. It was never stored, never scored
                # and never sent. Re-reading a few hours is free: the `seen`
                # ledger makes a re-fetched item a no-op.
                since_dt = since_dt - timedelta(hours=DELTA_OVERLAP_HOURS)
            items = fetch_fn(since_dt)
            if items is None:
                print(f"  [warn] {ticker} {source} fetch failed - NOT advancing "
                      f"delta (will retry from {since_dt.strftime('%Y-%m-%d %H:%M')}).")
                stat = source_stats.setdefault(source, {"fetched": 0, "kept": 0,
                                                        "failed": 0})
                stat["failed"] += 1
                return None
            eff_max_age = (max(max_news_age_hours, max_age_hours_override)
                           if (max_age_hours_override and max_news_age_hours > 0)
                           else max_news_age_hours)
            if BACKFILL_HOURS and max_news_age_hours > 0:
                eff_max_age = max(eff_max_age, BACKFILL_HOURS + 24)
            for item in items:
                item["_source_status"] = status
                if max_age_hours_override:
                    item["_max_age_hours"] = eff_max_age
                if max_push_age_hours:
                    item["_max_push_age_hours"] = max_push_age_hours
            keeps = [it for it in items if status.get("status") != "drop"]
            accept = ingest_items(conn, all_new, source, keeps, ticker, since_dt,
                                  eff_max_age,
                                  relevance_resolved=relevance_resolved,
                                  sector_watch=sector_watch,
                                  sector_items=_sector_items,
                                  run_start=run_start, report=ingest_report)
            set_last_fetched(conn, ticker, source, now_utc_str)
            # Per-source observability: 'ran / 0 new' is otherwise
            # indistinguishable from a quiet day, and a source that has been
            # silently empty for weeks looks like healthy green badges.
            stat = source_stats.setdefault(source, {"fetched": 0, "kept": 0,
                                                    "failed": 0})
            stat["fetched"] += len(keeps)
            stat["kept"] += accept or 0
            return accept

        # 1) SEC filings (English, ADR regulatory coverage). A filing IS about
        #    the company by definition - no relevance filter needed.
        #
        #    Only for US-style symbols. EDGAR has nothing for "0700.HK" or
        #    "600519.SS", and the lookup does not fail cleanly: it returns None,
        #    which the fetch layer reads as "fetch failed" and therefore refuses
        #    to advance the delta - so a non-US ticker logged a SEC warning and
        #    burned an EDGAR request on EVERY run, forever.
        if src_on("sec"):
            if US_SYMBOL_RE.match(ticker or ""):
                fetch_source("SEC", lambda sd: fetch_sec_filings(ticker, sd, conn=conn),
                             src_status("sec", strict=False))
            else:
                print(f"  {ticker}: not a US-listed symbol - skipping SEC "
                      f"(nothing in EDGAR).")

        # 1.5) HKEX official filings (dual-listed ADRs like QFIN 03660, LU 06623,
        #      and HK stocks). Free, exact stockId-scoped, breaks hours before US
        #      market open (earnings dates, inside info, buyback disclosures).
        hk_code = deepseek_hk_code(meta, ticker)
        if src_on("hkex") and (hk_code or ticker.endswith(".HK")):
            fetch_source(
                "HKEX",
                lambda sd, hc=hk_code: fetch_hkex_filings(
                    ticker, since_dt=sd, hk_code=hc,
                    name_zh=meta.get("name_zh") or ""),
                src_status("hkex", strict=False),
                since_override=datetime.now(EASTERN) - timedelta(days=14),
                max_age_hours_override=15 * 24,
                max_push_age_hours=14 * 24)

        # 2) Chinese sources (the alpha) - require Chinese search terms.
        if zh_terms:
            # Google News, Chinese editions (OR-batched into ONE query per
            # ticker to avoid Google News 429 rate-limit storms: previously 3
            # terms x 2 editions = 6 requests/ticker triggered 55 failures on
            # tail tickers CAAS/QFIN/LU/TIGR). HK edition is kept for dual/HK-
            # listed names (QFIN 03660, LU 06623) and skipped for US-only names.
            if src_on("google_news_zh"):
                gnzh_editions = (GOOGLE_NEWS_EDITIONS_ZH
                                 if (hk_code or ticker.endswith(".HK"))
                                 else (GOOGLE_NEWS_EDITIONS_ZH[0],))

                def _gnzh(sd, terms=zh_terms[:3], eds=gnzh_editions):
                    q_terms = " OR ".join(f'"{t}"' if " " in t else t for t in terms)
                    q = f"({q_terms}) when:14d" if len(terms) > 1 else f"{q_terms} when:14d"
                    return fetch_google_news_zh(q, ticker, sd, editions=eds)
                fetch_source("GoogleNewsZH", _gnzh, src_status("google_news_zh"))

            # Eastmoney search - one query per term (capped), already
            # title-filtered by the fetcher. Only treat as a total failure when
            # EVERY term fails (don't throw away 7 successful terms if 1 times out).
            if src_on("eastmoney"):
                def _em(sd, terms=zh_terms[:EASTMONEY_MAX_QUERIES]):
                    out, failed = [], 0
                    for term in terms:
                        res = fetch_eastmoney_search(term, sd, terms=zh_terms)
                        if res is None:
                            failed += 1
                            continue
                        out.extend(res)
                    return None if (terms and failed == len(terms)) else out
                fetch_source("Eastmoney", _em, src_status("eastmoney", strict=False))

            # Eastmoney 股吧 - Chinese retail discussion + the Chinese write-up
            # of a filing, per ticker, free and server-rendered. Strict
            # relevance still applies, so board chatter that never names the
            # company cannot reach the digest.
            if src_on("guba"):
                fetch_source("Guba",
                             lambda sd: fetch_guba(ticker, sd, terms=zh_terms),
                             src_status("guba"))

            # Baidu news (best-effort, one query using the main name).
            if src_on("baidu"):
                fetch_source("Baidu",
                             lambda sd: fetch_baidu_news(zh_terms[0], sd, terms=zh_terms),
                             src_status("baidu", strict=False))

        # 2.4) Tavily news search - the scarce resource (free plan = 1,000
        #      credits/month). Skipped when the free sources already covered this
        #      ticker this run, plus daily/monthly caps enforced inside.
        #
        #      OUTSIDE the zh_terms block on purpose: it used to sit inside it,
        #      which meant Tavily NEVER ran for a ticker with no Chinese name -
        #      i.e. every US/European stock, and any Chinese company whose
        #      Chinese name discovery had not run yet. Those tickers were left
        #      with SEC + Google News EN only.
        if src_on("tavily"):
            # Count only items THIS run found: rescued orphans are re-queued
            # from previous runs, and letting them satisfy the "free sources
            # already covered it" test silently skipped the paid searches
            # (run history showed rescued_items 8 on a single run).
            tav_terms = zh_terms + en_terms
            free_count = sum(1 for it in all_new
                             if it.get("ticker") == ticker and not it.get("rescued"))
            min_free = _cfg_int(config, "tavily_min_free_items", TAVILY_MIN_FREE_ITEMS)
            if not tav_terms:
                print(f"  {ticker}: no company terms yet - skipping Tavily "
                      f"(a search with no terms would return anything).")
            elif free_count >= min_free:
                print(f"  {ticker}: free sources already found {free_count} "
                      f"item(s) this run - skipping Tavily (saving credits).")
            else:
                tav_query = " OR ".join((zh_terms[:2] + en_terms[:2]) or [ticker])
                fetch_source(
                    "Tavily",
                    lambda sd: fetch_tavily(tav_query, secrets, config, sd,
                                            terms=tav_terms),
                    src_status("tavily", strict=False))

        # 2.45) DeepSeek Search - the third paid source, and the cheapest by two
        #       orders of magnitude ($0.75 / 1,000 successful searches; empty
        #       results are free). Unlike Tavily/EXA it has its OWN Chinese
        #       index, so for a ticker with Chinese names it runs ALWAYS
        #       (parallel coverage), and because the budget is independent it
        #       keeps working when either of the other two is capped.
        ds_terms = zh_terms + en_terms
        ds_ok = bool(deepseek_key(secrets, config))
        if src_on("deepseek_search"):
            if not ds_terms:
                print(f"  {ticker}: no company terms yet - skipping DeepSeek "
                      f"Search (a search with no terms would return anything).")
            elif not ds_ok:
                print(f"  {ticker}: no DeepSeek key - skipping DeepSeek Search "
                      f"(use ai_provider=deepseek or add a DeepSeek key).")
            else:
                display = deepseek_name(meta, zh_terms, en_terms, ticker)
                fetch_source(
                    "DeepSeekSearch",
                    lambda sd: fetch_deepseek_search(
                        deepseek_ticker_query(meta, zh_terms, en_terms, ticker, sd),
                        secrets, config, sd, limit=10, terms=ds_terms,
                        ori_question=f"What news about {display} matters to an "
                                     f"investor this week?"),
                    src_status("deepseek_search", strict=False))

        # 2.46) Corporate actions - a rolling 3-week window, because an
        #       announcement is made ONCE. Lift the ingest/push age ceilings to
        #       match DEEPSEEK_CORP_DAYS so paid results >4 days old are NOT
        #       immediately discarded as stale. Repeat coverage is stopped
        #       downstream by the seen/story ledger.
        if src_on("deepseek_corp") and ds_ok and zh_terms:
            display = deepseek_name(meta, zh_terms, en_terms, ticker)
            fetch_source(
                "DeepSeekCorp",
                lambda sd: fetch_deepseek_search(
                    deepseek_corp_query(display, sd), secrets, config, sd,
                    limit=10, terms=ds_terms,
                    event_terms=DEEPSEEK_CORP_TERMS,
                    ori_question=f"Any corporate action for {display}: reverse "
                                 f"split, ADS ratio, buyback, delisting?"),
                src_status("deepseek_corp", strict=False),
                since_override=datetime.now(EASTERN)
                - timedelta(days=DEEPSEEK_CORP_DAYS),
                max_age_hours_override=(DEEPSEEK_CORP_DAYS + 1) * 24,
                max_push_age_hours=DEEPSEEK_CORP_DAYS * 24)

        # 2.47) HK listing code / filings - same rolling window. A Chinese ADR
        #       that is also HK-listed (LU 06623, QFIN 03660) publishes
        #       announcements there first, and Chinese portals summarise them
        #       within hours.
        if src_on("deepseek_hk") and ds_ok and hk_code and zh_terms:
            display = deepseek_name(meta, zh_terms, en_terms, ticker)
            fetch_source(
                "DeepSeekHK",
                lambda sd: fetch_deepseek_search(
                    deepseek_hk_query(hk_code, display, sd), secrets, config, sd,
                    limit=10, terms=ds_terms,
                    event_terms=DEEPSEEK_CORP_TERMS),
                src_status("deepseek_hk", strict=False),
                since_override=datetime.now(EASTERN)
                - timedelta(days=DEEPSEEK_CORP_DAYS),
                max_age_hours_override=(DEEPSEEK_CORP_DAYS + 1) * 24,
                max_push_age_hours=DEEPSEEK_CORP_DAYS * 24)

        # 2.48) One financial-paper site per day (rotation). A single site:
        #       clause plus after: works; a multi-site OR group with before:
        #       and lang: returned almost nothing.
        if src_on("deepseek_press") and ds_ok and zh_terms:
            display = deepseek_name(meta, zh_terms, en_terms, ticker)
            site = deepseek_press_site()
            fetch_source(
                "DeepSeekPress",
                lambda sd: fetch_deepseek_search(
                    deepseek_press_query(display, site, sd), secrets, config, sd,
                    limit=8, terms=ds_terms,
                    event_terms=DEEPSEEK_PRESS_TERMS),
                src_status("deepseek_press", strict=False),
                since_override=datetime.now(EASTERN)
                - timedelta(days=DEEPSEEK_PRESS_DAYS),
                max_age_hours_override=(DEEPSEEK_PRESS_DAYS + 1) * 24,
                max_push_age_hours=DEEPSEEK_PRESS_DAYS * 24)

        # 2.5) Google News restricted to the company's OWN websites (site:)
        #      - catches official announcements / press releases that no news
        #      outlet picks up. Free, no Tavily credits.
        if site_domains and src_on("google_news_site"):
            site_query = " OR ".join(f"site:{d}" for d in site_domains)
            print(f"  {ticker}: official-site search -> {site_query}")
            fetch_source(
                "GoogleNewsSite",
                lambda sd: fetch_rss(google_news_url(site_query, "zh"), ticker, sd,
                                     source="GoogleNewsSite", lang="zh"),
                src_status("google_news_site", strict=False))

        # 2.6) Ticker-scoped English primary feeds (Yahoo Finance + Seeking Alpha):
        #      free, exact-ticker RSS carrying PR Newswire/GlobeNewswire releases,
        #      Nasdaq compliance notices, earnings transcripts and executive moves.
        if src_on("yahoo_finance"):
            fetch_source(
                "YahooFinance",
                lambda sd: fetch_yahoo_rss(ticker, since_dt=sd),
                src_status("yahoo_finance"))
        if src_on("seeking_alpha") and US_SYMBOL_RE.match(ticker or ""):
            fetch_source(
                "SeekingAlpha",
                lambda sd: fetch_seeking_alpha_rss(ticker, since_dt=sd),
                src_status("seeking_alpha"))

        # 3) Google News English - includes the company's EN names/brands so
        #    subsidiary news is found even when the ticker symbol isn't in it.
        if src_on("google_news_en"):
            # Quote every multi-word phrase so Google News OR precedence holds
            # ("Qifu Technology" OR "QFIN stock" OR "Qfin Holdings"), and keep
            # `when:14d` so fresh coverage beats old relevance-ordered pages.
            en_name = str((meta or {}).get("name_en") or "").strip().strip('"')
            raw_parts = ([en_name] if en_name else []) + [f"{ticker} stock"] + list(en_terms[:3])
            parts, seen_p = [], set()
            for p in raw_parts:
                p = str(p or "").strip().strip('"')
                if not p or p.lower() in seen_p:
                    continue
                seen_p.add(p.lower())
                parts.append(f'"{p}"' if " " in p else p)
            en_terms_q = " OR ".join(parts)
            en_query = (f"({en_terms_q}) when:14d" if len(parts) > 1 else f"{en_terms_q} when:14d") if parts else ""
            if en_query:
                fetch_source(
                    "GoogleNews",
                    lambda sd: fetch_rss(google_news_url(en_query, "en"), ticker, sd,
                                         source="GoogleNews", lang="en"),
                    src_status("google_news_en"))

        # 3.2) Substack deep dives & research notes (free): combines a strict
        #      `site:substack.com` query (discovering new authors) with native
        #      `/feed` RSS posts from configured `substack_feeds` (zero Google
        #      rate-limit cost). Strict relevance + homonym guards ensure only
        #      genuine company posts survive (never Tencent Yuanbao AI or
        #      unrelated posts from a followed author).
        if src_on("substack"):
            sub_q = substack_query_for_ticker(meta, en_terms, ticker)
            if sub_q or substack_feed_cache:
                def _substack(sd, q=sub_q, cache=substack_feed_cache, tk=ticker):
                    out = []
                    g_failed = False
                    if q:
                        res = fetch_rss(google_news_url(q, "en"), tk, sd,
                                        source="Substack", lang="en")
                        if res is None:
                            g_failed = True
                        else:
                            out.extend(res)
                    for r in cache:
                        it = dict(r)
                        it["ticker"] = tk
                        it["source"] = "Substack"
                        out.append(it)
                    if g_failed and not out:
                        return None
                    return out
                fetch_source(
                    "Substack",
                    _substack,
                    src_status("substack", strict=True),
                    since_override=datetime.now(EASTERN) - timedelta(days=14),
                    max_age_hours_override=15 * 24,
                    max_push_age_hours=7 * 24)

        # 3.5) Chinese fast-news wires (the real-time tape): one global fetch
        #      per wire per run, filtered here by this ticker's Chinese
        #      names/subsidiaries. This is where the alpha breaks first.
        for wire_src, wire_key in (("Eastmoney724", "eastmoney_724"),
                                   ("Sina724", "sina_724")):
            if not src_on(wire_key) or wire_src not in wire_cache:
                continue
            raw = wire_cache.get(wire_src)
            if raw is None:
                print(f"  [warn] {ticker} {wire_src} wire fetch failed - "
                      f"NOT advancing delta.")
                continue

            def _wire(sd, raw=raw, src=wire_src, terms=zh_terms):
                """Filter a global wire by this ticker's Chinese terms.

                An item that EXPLICITLY names the company (or a subsidiary) is
                ALWAYS kept for this ticker, even when it also contains a macro
                keyword like 助贷 / 中概股 / 金融监管总局 - previously skipping
                is_macro() first dropped company-specific regulatory flashes
                into the gap between per-ticker and macro tiers."""
                out = []
                subjects = set()
                for r in raw:
                    hay = f"{r.get('title', '')} {r.get('snippet', '')}"
                    if not any(_term_in_text(t, hay) for t in terms):
                        continue
                    # Same speaker filing several wire entries ("乐信CEO：...")
                    # is one story for this ticker - keep the first only.
                    subject = wire_subject_key(r.get("title", ""))
                    if subject:
                        if subject in subjects:
                            continue
                        subjects.add(subject)
                    it = dict(r)
                    it["source"] = src
                    out.append(it)
                return out

            # The wire query is the company's/subsidiaries' exact names, so
            # strict=True would double-filter and lose the semantic
            # match: the term filter above decides relevance.
            fetch_source(wire_src, _wire, src_status(wire_key, strict=False))

        # 3.6) EXA neural search - semantic recall: finds pages ABOUT the
        #      company that keyword search misses ("the Shenzhen-based insurer"
        #      instead of "Huize").
        #
        #      WHY THIS IS OFF BY DEFAULT NOW. EXA is the most expensive source
        #      per useful item and was the least productive:
        #        - an 8-result neural search is largely discarded before it can
        #          even be filtered (the log showed 5-8 of 8 dropped as
        #          stale/undated every ticker, every run);
        #        - the old query ended in the same sector words as the macro
        #          query (重大 监管 政策 影响 风险), so it returned sector
        #          articles that the relevance gate then rejected: 610 of 616
        #          stored Exa rows never mentioned the company.
        #      A paid credit per ticker per run bought ~0 usable items, so the
        #      per-ticker search is disabled unless you turn it back on with
        #      `exa_min_free_items` set high enough to matter. The EXA budget is
        #      better spent on the MACRO tier, where a semantic query genuinely
        #      finds differently-worded big news.
        if src_on("exa") and secrets.get("exa_api_key") \
                and config.get("exa_per_ticker", EXA_PER_TICKER_DEFAULT):
            free_count = sum(1 for it in all_new
                             if it.get("ticker") == ticker and not it.get("rescued"))
            exa_min_free = _cfg_int(config, "exa_min_free_items", EXA_MIN_FREE_ITEMS)
            if free_count >= exa_min_free:
                print(f"  {ticker}: free sources already found {free_count} item(s) "
                      f"this run - skipping EXA (saving credits).")
            else:
                # Company-name-only neural query: no sector words, so the
                # results have a chance of surviving the relevance gate.
                exa_query = " ".join(zh_terms[:2] + en_terms[:1]).strip()
                if exa_query:
                    fetch_source(
                        "Exa",
                        lambda sd: fetch_exa(exa_query, secrets, config, sd,
                                             limit=5, category="news"),
                        src_status("exa"))

        # 4) Company RSS feeds (configured per ticker) - source "RSS".
        feeds = (config.get("rss_feeds") or {}).get(ticker) or []
        if feeds:
            def _fetch_company_rss(sd, _feeds=feeds, _tk=ticker):
                rss_ok = True
                rss_items = []
                for feed_url in _feeds:
                    feed_items = fetch_rss(feed_url, _tk, sd, source="RSS", lang="en")
                    if feed_items is None:
                        rss_ok = False
                        print(f"  [warn] {_tk} RSS {feed_url} failed - NOT advancing delta.")
                        continue
                    rss_items.extend(feed_items)
                if not rss_ok and not rss_items:
                    return None
                return rss_items

            fetch_source(
                "RSS",
                _fetch_company_rss,
                {"status": "warn", "note": "own feed"})

        # Visibility: the relevance gate is the difference between a useful
        # digest and a firehose, so log exactly what it removed and why.
        kept_here = sum(1 for it in all_new if it.get("ticker") == ticker)
        if ingest_report:
            why = ", ".join(f"{k}={v}" for k, v in
                            sorted(ingest_report.items(), key=lambda kv: -kv[1]))
            print(f"  {ticker}: {kept_here} kept, {sum(ingest_report.values())} "
                  f"filtered out ({why}).")
        if _sector_items:
            print(f"  {ticker}: {len(_sector_items)} sector-watch item(s) "
                  f"(sector_watch is ON - separately capped).")
        if not site_domains:
            print(f"  {ticker}: no website in the lookup - official-site (site:) "
                  f"search skipped. Run --rediscover={ticker} to try to find it.")

    record["new_items"] = len(all_new)
    print(f"  {len(all_new)} new item(s) found (all stored in the news DB).")

    # ---- China macro + global markets: the "I HAVE TO KNOW" tiers ----
    # The tier is China-policy by design: Chinese wires, PBoC/CSRC/NFRA
    # regulator documents and Chinese-language macro queries. For a watchlist
    # with no Chinese exposure that is pure cost (and an EXA credit per run), so
    # when the user has NOT set macro_enabled explicitly, infer it from the
    # portfolio instead of defaulting to on. An explicit true/false always wins.
    if "macro_enabled" not in config:
        china_exposure = (any(build_zh_terms(m) for m in effective_meta.values())
                          or "china" in str(config.get("portfolio_note") or "").lower())
        config["macro_enabled"] = china_exposure
        print(f"  [macro] {'enabled' if china_exposure else 'skipped'} - inferred "
              f"from the watchlist (Chinese names: "
              f"{sum(1 for m in effective_meta.values() if build_zh_terms(m))}/"
              f"{len(effective_meta)}). Set macro_enabled in the config to override.")
    # Huge China policy news (rate cuts, stimulus, assisted-loan regulation)
    # gated FREE by regex; matched items reach one tiny batched AI call. The
    # gate now requires a strong China-policy pattern (or two distinct hits),
    # so US Fed/payrolls headlines are routed to the separate GLOBAL MARKETS
    # tier instead of arriving labelled as "China macro".
    macro_items = collect_macro_items(conn, config, secrets, wire_cache, src_on,
                                      initial_hours, run_start, now_utc_str,
                                      max_age_hours=max_news_age_hours)
    if rescued_macro:
        seen_mh = {_hash_of(it) for it in macro_items}
        for it in rescued_macro:
            if _hash_of(it) not in seen_mh:
                macro_items.append(it)
                seen_mh.add(_hash_of(it))
    for it in macro_items:
        txt = f"{it.get('title', '')} {it.get('snippet', '')}"
        tier = news_tier(txt, extra=macro_extra)
        if tier == "ticker" and (it.get("source") == "Sector" or is_sector_regulation(txt)):
            tier = "macro"
        it["_tier"] = tier
    macro_core = [it for it in macro_items if it.get("_tier") == "macro"]
    # Global items stay on the "MACRO" pseudo-ticker they were STORED under:
    # relabelling the copies to "GLOBAL" made every later write (update_news_ai,
    # mark_pushed) match zero rows, so those items kept importance IS NULL
    # forever and were re-queued by rescue_orphans. The tier is passed to
    # analyze_macro(pseudo=...) instead.
    global_items = [it for it in macro_items if it.get("_tier") == "global"]

    # Delivery state is DEFERRED until we know what Telegram accepted (see
    # persist_push_state at the end of the run).
    pending = {}

    macro_pushed = analyze_macro(macro_core, config, secrets, conn, run_start,
                                 pseudo="MACRO") if macro_core else []
    pending["CHINA MACRO"] = (macro_core, macro_pushed)
    if macro_core:
        print(f"  {len(macro_core)} China macro item(s) -> {len(macro_pushed)} "
              f"pushed (the 'must know' tier).")

    global_pushed = []
    if global_items and config.get("global_markets", GLOBAL_MARKETS_DEFAULT):
        global_pushed = analyze_macro(global_items, config, secrets, conn,
                                      run_start, pseudo="GLOBAL")
        print(f"  {len(global_items)} global-markets item(s) -> "
              f"{len(global_pushed)} pushed.")
    elif global_items:
        # Close these staging rows intentionally so promote_stale_staging() does
        # not treat them as an interrupted run on the next cycle.
        g_sids = [it.get("_staging_id") for it in global_items if it.get("_staging_id")]
        if g_sids:
            promote_run(conn, [], staging_ids=g_sids)
        print(f"  {len(global_items)} global-markets item(s) skipped "
              f"(global_markets is OFF - enable it in the panel if you want a "
              f"GLOBAL MARKETS section).")
    pending["GLOBAL MARKETS"] = (global_items, global_pushed)

    # Re-queue previously AI-scored rows whose Telegram send failed last run
    # (zero extra LLM tokens).
    delivery_retries = rescue_failed_deliveries(conn, config)
    retry_stock = [it for it in delivery_retries
                   if (it.get("ticker") or "").upper() not in PSEUDO_TICKERS]
    retry_macro = [it for it in delivery_retries
                   if (it.get("ticker") or "").upper() in PSEUDO_TICKERS]
    if retry_macro:
        macro_cap = _cfg_int(config, "macro_max_per_run", 3)
        seen_m = {_hash_of(it) for it in macro_pushed}
        for it in retry_macro:
            if _hash_of(it) not in seen_m and len(macro_pushed) < macro_cap:
                macro_pushed.append(it)
                seen_m.add(_hash_of(it))
        pending["CHINA MACRO"] = (list(macro_core) + retry_macro, macro_pushed)
    if delivery_retries:
        print(f"  [retry] re-queued {len(delivery_retries)} item(s) from a "
              f"previous failed Telegram delivery (no extra AI calls).")

    macro_digest = format_macro(macro_pushed)
    global_digest = format_global_markets(global_pushed)

    # ---- Optional 🏭 SECTOR CONTEXT tier (sector_watch, default OFF) ----
    sector_pushed = collect_sector_watch(sector_report, conn, config, secrets,
                                         run_start, meta_map=effective_meta) \
        if any(sector_report.values()) else []
    sector_all = [it for items in (sector_report or {}).values() for it in items]
    pending["SECTOR CONTEXT"] = (sector_all, sector_pushed)
    if sector_pushed:
        print(f"  {len(sector_pushed)} sector-context item(s) pushed "
              f"(sector_watch is ON).")
    sector_digest = format_sector_watch(sector_pushed)

    # ---- collapse the same story arriving from several sources ----
    # The per-source hash cannot see across sources, so one earnings release
    # used to enter the pipeline 4-6 times (GoogleNewsZH + GoogleNews + Tavily
    # + Exa) and fill the digest with copies of one event. Only the best
    # sourced copy competes for a digest seat; the others are still analysed
    # and stored for browsing, but can never be pushed.
    all_new, collapsed = dedupe_same_story(all_new)
    if collapsed:
        print(f"  [dedup] collapsed {collapsed} same-story duplicate(s) from "
              f"other sources (kept the best-sourced copy of each).")

    # Keep only the freshest items for the AI pass when there's a flood.
    # Real publish dates first; undated items (rare Tavily/Baidu hits) fall
    # back to first_seen so they are NOT treated as the oldest and trimmed.
    def _sort_key(it):
        for key in ("published_at", "date"):
            dt = _parse_pub(it.get(key) or "")
            if dt:
                return dt
        fs = it.get("first_seen")
        if fs:
            try:
                return datetime.strptime(fs, "%Y-%m-%d %H:%M:%S").replace(tzinfo=EASTERN)
            except Exception:
                pass
        # Aware, like every other branch - a naive datetime.min here would
        # raise TypeError when sorting mixed-aware datetimes.
        return datetime.min.replace(tzinfo=EASTERN)
    all_new.sort(key=_sort_key, reverse=True)

    # Trim AFTER dedup so far fewer items are lost to the cap. Anything trimmed
    # is inserted UNSCORED (importance IS NULL) into `news` so rescue_orphans()
    # analyzes it on the next run: merely deleting from `seen` could NOT recover
    # trimmed items because `last_fetched` had already advanced past their dates.
    max_to_filter = _cfg_int(config, "max_items_per_run", 40)
    if len(all_new) > max_to_filter:
        trimmed = all_new[max_to_filter:]
        all_new = all_new[:max_to_filter]
        deferred = 0
        for it in trimmed:
            if NO_WRITE:
                continue
            try:
                if it.get("rescued"):
                    # Do not burn a retry attempt on a backlog item deferred by
                    # the per-run cap before AI analysis even saw it.
                    conn.execute(
                        "UPDATE news SET rescues = MAX(0, COALESCE(rescues, 0) - 1) "
                        "WHERE ticker=? AND source=? AND item_hash=?",
                        (it["ticker"], it["source"], _hash_of(it)))
                else:
                    insert_news(conn, it)
                sids = ([it["_staging_id"]] if it.get("_staging_id") else []) + list(
                    it.get("_superseded_staging_ids") or [])
                for sid in sids:
                    conn.execute("UPDATE staging SET promoted=1 WHERE id=?", (sid,))
                deferred += 1
            except Exception:
                pass
        try:
            conn.commit()
        except Exception:
            pass
        print(f"  Trimming to the {max_to_filter} most recent for AI analysis "
              f"({len(trimmed)} deferred, {deferred} saved unscored for rescue_orphans).")

    # Any stored row that never reached the AI has no English title, which makes
    # the panel unreadable for a Chinese-only reader (this is exactly what left
    # 30 Chinese rows in the browser view). Translate them in one batched call -
    # cheap (a dozen headlines per call) and it means every stored item is always
    # readable, whether or not it made the digest.
    if not NO_WRITE:
        try:
            n_tr, n_seen_rows = translate_stored_news(conn, config, secrets,
                                                      limit=60)
            if n_tr:
                print(f"  [translate] filled in English titles for {n_tr} "
                      f"stored item(s) that had none.")
        except Exception as exc:
            print(f"  [warn] translating stored titles failed: {exc}", file=sys.stderr)

    pushed = []
    enriched = []
    if all_new:
        # ---- AI analysis: translate + summarize + score + dedup in ONE call
        # per ticker (the seen-ledger history is folded into the prompt, so no
        # separate semantic-dedup AI call is needed - half the AI calls). ----
        enriched = ai_analyze(all_new, config, secrets, effective_meta,
                              conn=conn, run_start=run_start)
        # One row per EVENT (same-event copies and AI-irrelevant rows are not
        # stored separately).
        promoted, copies, known = promote_run(conn, enriched, run_id=run_start)
        irrel = sum(1 for it in enriched if it.get("relevant") is False)
        if copies or known or irrel:
            print(f"  [events] {len(enriched)} item(s) -> {promoted} event row(s); "
                  f"{copies} copy(ies) + {known} repeat(s) + {irrel} irrelevant not stored.")
    if retry_stock:
        seen_e = {(it.get("ticker"), it.get("source"), _hash_of(it)) for it in enriched}
        for it in retry_stock:
            k = (it.get("ticker"), it.get("source"), _hash_of(it))
            if k not in seen_e:
                enriched.append(it)
                seen_e.add(k)
    if enriched:
        # Push selection FIRST: the regulatory force-push mutates importance /
        # category in place, so it must run before update_news_ai persists the
        # boosted values (otherwise the DB would show the pre-boost score).
        pushed = select_push_items(enriched, config, conn=conn, now=start_time)
        for it in enriched:
            if not it.get("_delivery_retry"):
                update_news_ai(conn, it)
        # Delivery state is deferred to persist_push_state() once we know which
        # sections Telegram accepted.
        pending["DIGEST"] = (enriched, pushed)
        floor = _cfg_int(config, "push_min_importance", 5)
        max_digest = _cfg_int(config, "max_digest_items", 10)
        max_per_ticker = max(1, _cfg_int(config, "push_max_per_ticker", 2))
        print(f"  Pushing {len(pushed)} item(s) to Telegram "
              f"(importance >= {floor}, cap {max_digest}, max {max_per_ticker}/ticker). "
              f"{len(enriched) - len(pushed)} item(s) stored for browsing.")
        reasons = push_decision_counts(enriched)
        if reasons:
            print("  Not pushed: " + ", ".join(f"{k}={v}" for k, v in
                                               sorted(reasons.items(),
                                                      key=lambda kv: -kv[1])) + ".")
    elif not macro_pushed and not global_pushed and not sector_pushed:
        print("  No new items - nothing to do.")

    # The "and N more stored" number comes from the DATABASE, not from all_new:
    # items trimmed by the per-run cap and same-story copies were inserted but
    # never entered all_new, so the old arithmetic understated the archive.
    # Subtract items about to be pushed in THIS run (persist_push_state marks
    # pushed=1 only after Telegram accepts them).
    try:
        unpushed_this_run = conn.execute(
            "SELECT COUNT(*) FROM news WHERE pushed=0 AND first_seen >= ?",
            (run_start,)).fetchone()[0]
        pushed_this_run = sum(
            1 for it in (list(pushed) + list(macro_pushed)
                         + list(global_pushed) + list(sector_pushed))
            if (it.get("first_seen") or "") >= run_start
        )
        stored_count = max(0, unpushed_this_run - pushed_this_run)
    except sqlite3.Error:
        stored_count = max(0, len(all_new) - len(pushed))
    digest = format_digest(pushed, len(tickers),
                           stored_count=stored_count,
                           run_label=_run_label(start_time),
                           web_url=config.get("web_url", "")) if pushed else None
    # Every section that has content: macro -> global markets -> the per-stock
    # digest -> optional sector context (so the stock items stay the headline).
    digests = []
    if macro_digest:
        digests.append(("CHINA MACRO", macro_digest))
    if global_digest:
        digests.append(("GLOBAL MARKETS", global_digest))
    if digest:
        digests.append(("DIGEST", digest))
    if sector_digest:
        digests.append(("SECTOR CONTEXT", sector_digest))

    delivered = set()
    failed_sections = set()
    if digests:
        if dry_run:
            for name, msg in digests:
                print("\n" + "=" * 60)
                print(f"DRY RUN - {name} (would be sent to Telegram):")
                print("=" * 60)
                print(msg)
                print("=" * 60)
        elif token and chat_id:
            for name, msg in digests:
                if send_telegram(token, chat_id, msg)[0]:
                    delivered.add(name)
                else:
                    failed_sections.add(name)
                    record["alerts_failed"] = \
                        record.get("alerts_failed", []) + [name.lower()]
                    print(f"  [warn] Telegram rejected the {name} section - its "
                          f"items stay un-pushed and will be retried next run.",
                          file=sys.stderr)
            if delivered:
                print(f"  Digest sent (macro {len(macro_pushed)} + global "
                      f"{len(global_pushed)} + regular {len(pushed)} + sector "
                      f"{len(sector_pushed)} item(s)); {len(delivered)}/"
                      f"{len(digests)} section(s) delivered.")
            elif record.get("alerts_failed"):
                record["status"] = "error"
                record["error"] = ("Telegram delivery failed: "
                                   + ", ".join(record["alerts_failed"]))
        else:
            print("  Digest ready but Telegram is NOT configured - nothing was "
                  "delivered, so nothing is marked as pushed (set the bot token "
                  "and chat id in the panel's Configuration tab).")
    elif snapshot and token and chat_id and not dry_run:
        # Manual run with nothing push-worthy: deliver the current picture.
        snap_msg = build_snapshot(conn)
        if snap_msg and send_telegram(token, chat_id, snap_msg)[0]:
            print("  Manual snapshot sent (nothing push-worthy - current picture).")
        elif snap_msg:
            record["alerts_failed"] = record.get("alerts_failed", []) + ["snapshot"]
        else:
            print("  Manual snapshot: nothing notable in the last 24h - nothing sent.")
    elif snapshot and dry_run:
        snap_msg = build_snapshot(conn)
        if snap_msg:
            print("\n" + "=" * 60)
            print("DRY RUN - manual snapshot would be sent:")
            print("=" * 60)
            print(snap_msg)
            print("=" * 60)
        else:
            print("  (snapshot: nothing notable in the last 24h)")
    elif enriched or macro_pushed or global_pushed or sector_pushed:
        print("  No items to push - nothing sent.")

    # ---- persist delivery state: only what Telegram actually accepted ----
    sent_count = persist_push_state(conn, pending, delivered, now=start_time,
                                    failed_sections=failed_sections)
    record["sent_items"] = sent_count
    if failed_sections and not delivered and not dry_run and token and chat_id:
        print("  NOTE: nothing was delivered, so failed section item(s) "
              "are flagged for retry next run.")

    conn.close()
    record["source_stats"] = source_stats
    if source_stats:
        summary = ", ".join(
            f"{name} {st['kept']}/{st['fetched']}"
            + (f" ({st['failed']} failed)" if st.get("failed") else "")
            for name, st in sorted(source_stats.items()))
        print(f"  Sources (kept/fetched): {summary}")
        silent = source_health_warnings(source_stats)
        for line in silent:
            print(f"  [warn] {line}")
        if silent:
            record["source_warnings"] = silent
    record["duration_sec"] = round((datetime.now(EASTERN) - start_time).total_seconds(), 2)
    # A scheduled run that delivered nothing is indistinguishable from a run
    # that never happened, so after a couple of them say so once. Called BEFORE
    # append_run_record so this run is not counted twice in the streak. Guarded:
    # a status line must never be able to fail a run whose digest already went out.
    try:
        maybe_send_quiet_heartbeat(record, config, token, chat_id,
                                   label=_run_label(start_time), dry_run=dry_run)
    except Exception as exc:
        print(f"  [warn] quiet-run heartbeat failed: {exc}", file=sys.stderr)
    append_run_record(record)


def _is_broken_pipe(exc):
    """True when the failure is only 'nobody is reading our output any more'.

    Closing the terminal/panel that launched a run, or piping the output into
    `head`/`tail` (which exit once they have their lines), makes Python's next
    print() raise EPIPE. That says nothing about the pipeline itself, so it must
    not be reported as a failure - a red badge for "you closed the window"
    teaches you to ignore the red badge.
    """
    if isinstance(exc, BrokenPipeError):
        return True
    return isinstance(exc, OSError) and getattr(exc, "errno", None) == errno.EPIPE


def _record_crash(exc):
    """Write a run-history row for a crash, keeping whatever progress we had.

    The old handler wrote only timestamp/status/error, so every failure showed
    up in the panel as 0 tickers / 0 new / 0 sent / no duration - which reads
    like "it ran and found nothing" instead of "it died before counting".
    """
    now = datetime.now(EASTERN)
    # main() publishes its in-flight record, so reuse it and keep the counters
    # accumulated up to the point of failure.
    rec = dict(_RUN_RECORD) if isinstance(_RUN_RECORD, dict) else {}
    rec.setdefault("timestamp", now.strftime("%Y-%m-%d %H:%M:%S %Z"))
    # Always define duration_sec, even when there is no start time to measure
    # from (a crash before main() built its record): otherwise the key is simply
    # missing and the row is a different shape from every other row.
    rec.setdefault("duration_sec", None)
    if rec["duration_sec"] is None and _RUN_START is not None:
        rec["duration_sec"] = round((now - _RUN_START).total_seconds(), 2)
    rec["tickers_checked"] = rec.get("tickers_checked") or 0
    rec["new_items"] = rec.get("new_items") or 0
    rec["sent_items"] = rec.get("sent_items") or 0
    if _is_broken_pipe(exc):
        rec["status"] = "interrupted"
        rec["error"] = ("stopped early: the output reader disconnected (broken "
                        "pipe) - e.g. the window was closed or the output was "
                        "piped into head/tail. Nothing failed in the app.")
    elif isinstance(exc, KeyboardInterrupt):
        rec["status"] = "interrupted"
        rec["error"] = "stopped by Ctrl-C - not a failure."
    else:
        rec["status"] = "error"
        rec["error"] = f"unhandled: {type(exc).__name__}: {exc}"
    append_run_record(rec)


if __name__ == "__main__":
    try:
        main()
    except (Exception, KeyboardInterrupt) as exc:
        # Never die silently: log the traceback AND record it in the run history
        # so the panel shows what happened (and how far the run got).
        # KeyboardInterrupt is a BaseException, so it needs naming explicitly -
        # `except Exception` alone would let Ctrl-C escape unrecorded.
        import traceback
        try:
            traceback.print_exc()
        except Exception:
            pass
        try:
            _record_crash(exc)
        except Exception:
            pass
        sys.exit(130 if isinstance(exc, KeyboardInterrupt) else 1)
