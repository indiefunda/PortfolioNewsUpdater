"""Immutable defaults, API URLs, quality-gate constants, and prompt helpers."""

from __future__ import annotations

import re
from typing import Any
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
# Wall-clock zone for the Chinese sources (Eastmoney search / 7x24 wire, Sina
# 7x24): their naive date strings are BEIJING time, not Eastern. Parsing them
# as Eastern made items look ~12h older than they are, so the delta filter
# (pub_dt < since_dt) could drop brand-new wire items inside the lookback
# window. Chinese fetchers normalize their dates via _zh_date_to_et().
BEIJING = ZoneInfo("Asia/Shanghai")

HEADERS: dict[str, str] = {
    "User-Agent": "PortfolioNewsUpdater/2.0 (personal stock news monitor)",
    "Accept-Encoding": "gzip, deflate",
}

TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"

# AI provider default (DeepSeek is OpenAI-compatible).
DEFAULT_AI_BASE = "https://api.deepseek.com"
DEFAULT_AI_MODEL = "deepseek-v4-flash"

RUN_HISTORY_LIMIT = 200
DB_SIZE_LIMIT_BYTES = 50 * 1024 * 1024  # 50 MB

# Content-aware junk purge, applied by prune_db on every run: a stored row that
# was never pushed and scored at or below this bar is deleted once it is older
# than the grace window (so the panel keeps showing what just arrived). 0 turns
# it off. The manual --purge-junk command remains for a one-off cleanup.
JUNK_IMPORTANCE_MAX = 2
JUNK_GRACE_HOURS = 36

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
DEEPSEEK_PRESS_SITES: tuple[str, ...] = (
    "stcn.com", "cls.cn", "yicai.com", "21jingji.com", "cnstock.com",
)
# The corporate/HK queries return a lot of profile and quote pages for a quiet
# name (measured: "奇富科技 (QFIN) 公司做什麼", "03660.HK奇富科技-S", HKEX PDF
# covers). A result must carry an EVENT word to be worth ingesting; otherwise
# it is a fact sheet, not news.
DEEPSEEK_CORP_TERMS: tuple[str, ...] = (
    "合股", "并股", "拆股", "ads", "退市", "私有化", "回购", "分红", "派息",
    "供股", "盈利预警", "盈警", "业绩预告", "业绩快报", "亏损", "财报",
    "公告", "委任", "辞任", "董事", "股东", "减持", "增持", "诉讼", "罚",
    "监管", "停牌", "复牌", "要约", "收购", "出售",
    # English titles from HKEX summaries and English wires.
    "appointment", "cfo", "resign", "dividend", "buyback", "reverse split",
    "delisting", "profit warning", "earnings", "annual general meeting",
)
DEEPSEEK_PRESS_TERMS: tuple[str, ...] = DEEPSEEK_CORP_TERMS + (
    "业绩", "营收", "净利", "目标价", "评级", "分析师", "股价", "下跌",
    "上涨", "传闻", "回应", "合作", "发布", "推出",
)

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
TAVILY_MAX_DAILY_SEARCHES = 30
TAVILY_MAX_MONTHLY_SEARCHES = 900
# If the free sources (GoogleNewsZH + Eastmoney + Baidu) already found at
# least this many NEW items for a ticker in the current run, skip Tavily for
# it (budget save - Tavily is the scarce resource).
TAVILY_MIN_FREE_ITEMS = 4

# Hard freshness backstop: any item whose PUBLISH time is older than this
# many hours is dropped at ingestion, regardless of what the source returned.
MAX_NEWS_AGE_HOURS = 96

# Any item whose publish time is older than this is stored but NEVER pushed,
# no matter what the AI scored it. Regulatory force-pushes are exempt.
PUSH_MAX_AGE_HOURS = 72
ORPHAN_RESCUE_LIMIT = 120
ORPHAN_MAX_RESCUES = 3

SECTOR_WATCH_DEFAULT = False
SECTOR_WATCH_MAX_PER_RUN = 2
GLOBAL_MARKETS_DEFAULT = False
GLOBAL_MARKETS_MAX_PER_RUN = 2
MACRO_STORE_MAX_PER_RUN = 12
MACRO_SOURCE_PRIORITY: dict[str, int] = {
    "Sector": 0,        # industry rules by theme (15 lenders audited, etc.)
    "Regulator": 1,     # NFRA/CSRC/PBoC penalty documents
    "ExaMacro": 2,      # semantic macro
    "GoogleNewsMacro": 2,
    "Eastmoney724": 3,  # the wire tape
    "Sina724": 3,
}
MACRO_MIN_IMPORTANCE = 6
MACRO_TRIAGE_POOL_MAX = 60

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


def portfolio_brief(config: dict[str, Any], limit: int = 14) -> str:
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


def relevance_test_prompt(config: dict[str, Any]) -> str:
    """The relevance test with THIS user's holdings in it (see above)."""
    return RELEVANCE_TEST_HEADER.format(holdings=portfolio_brief(config))


STORY_JACCARD_MIN = 0.6
STORY_CONTAINMENT_MIN = 0.82
DUP_PURGE_SIMILARITY = 0.55

JUNK_CONTENT_PATTERNS: tuple[str, ...] = (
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
    r"个股概览|個股概覽", r"实时行情|實時行情", r"走势图|走勢圖",
    r"行情走势|行情走勢", r"公司资料|公司資料",
    r"公司概况|公司概況", r"财务概况|財務概況", r"热门讨论|熱門討論",
    r"怎么样\s*[-–—]", r"财务排雷|財務排雷", r"机构持股与主要股东|機構持股與主要股東",
    # Chinese daily closing-price bot recaps (Stockstar / Sina newbd):
    r"收盘(?:报|涨|跌|收平).*?(?:[%％]|美元|港元|元/股)",
    r"收(?:涨|跌)\s*[\d.]+\s*[%％].*成交额",
    # Forex-broker SEO scraper clones recycling the same China fintech pieces:
    r"[-–—]\s*(?:atfx|ebc|ig|tickmill|vantage|fxpro|ec\s*markets|xm|exness|"
    r"ic\s*markets|pepperstone|avatrade)[^\s]{0,16}(?:外汇|外匯|官网|官網|平台)",
    # Profile / quote pages the new DeepSeek fan-out surfaced for quiet names.
    r"公司做什麼|公司做什么", r"首页概览|首頁概覽", r"过往股价|過往股價",
    r"公司简介|公司簡介", r"公司概览|公司概覽",
    r"stock price ?& ?overview", r"quote and record", r"historical prices",
    r"股价、新闻、报价|股價、新聞、報價", r"^[0-9]{4,5}\.hk",
    # A bare "Company (TICKER)" title and an F10 fact sheet are quote pages.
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
    r"(?:may|could|might)\s+(?:be|trade)\s+below\s+fair\s+value|trading\s+below\s+fair\s+value",
    r"press releases?$", r"earnings calendar for", r"options chain",
    # Bare stock-price quote cards ("YB US$11.39 Yuanbao Inc.", "LX $4.20 ...").
    r"^\s*[a-z]{1,5}(?:\.[a-z]{1,2})?\s+(?:us|hk|cn|s|a|c)?\$\s*\d+(?:\.\d+)?",
    r"^\s*[a-z0-9.\-]{1,8}\s*[-–—|:]\s*(?:us|hk|cn)?\$\s*\d+(?:\.\d+)?",
    # English translations of Chinese risk-screener cards (Guchacha / 财务排雷).
    r"financial risk screening",
    r"health check\s+\d+\s+points",
    r"\bguchacha\b|股查查",
)


def is_junk_content(text: Any) -> bool:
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


PUSH_REPEAT_HISTORY = 160
PUSH_REPEAT_JACCARD = 0.62
EVENT_REPEAT_WINDOW_DAYS = 7

# US class-share / rights symbol pattern (rejects non-US suffixes like VOD.L).
US_SYMBOL_RE = re.compile(r"^[A-Z]{1,5}$|^[A-Z]{1,5}\.(?:A|B|C|U|WS|RT|PR)$")

# Built-in HK listing codes for major dual-listed Chinese fintech ADRs.
KNOWN_HK_CODES: dict[str, str] = {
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

WIRE_HEADERS: dict[str, str] = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
}
