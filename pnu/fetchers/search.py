"""Budgeted paid search fetchers: Tavily, EXA neural search, and DeepSeek Search/Fetch."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import re
import sys
import urllib.parse

import requests
from typing import Any

from pnu import state
from pnu.config import (
    DEEPSEEK_FETCH_API,
    DEEPSEEK_MAX_DAILY_SEARCHES,
    DEEPSEEK_MAX_MONTHLY_SEARCHES,
    DEEPSEEK_PRESS_SITES,
    DEEPSEEK_SEARCH_API,
    EASTERN,
    EXA_API,
    EXA_MAX_DAILY_SEARCHES,
    EXA_MAX_MONTHLY_SEARCHES,
    HEADERS,
    KNOWN_HK_CODES,
    TAVILY_API,
    TAVILY_MAX_DAILY_SEARCHES,
    TAVILY_MAX_MONTHLY_SEARCHES,
    is_junk_content,
)
from pnu.dates import (
    _date_from_url,
    _parse_pub,
    _pub_before_since,
    _zh_date_to_et,
)
from pnu.dedup import (
    _event_terms_hit,
    is_chinese,
    is_junk_url,
)
from pnu.relevance import (
    _latin_name_variants,
    company_stems,
    tavily_term_match,
)
from pnu.state import (
    _cfg_int,
    _read_json,
    _write_json,
)

# ---------------------------------------------------------------------------
# Tavily - agent-grade news search (free plan: 1,000 credits/month)
# ---------------------------------------------------------------------------
def tavily_usage_today() -> dict[str, Any]:
    """Usage tracker: daily count (resets at midnight ET) + monthly count
    (resets on the 1st). Both caps are enforced so the free 1,000/month
    plan can never be blown through."""
    data = _read_json(state.TAVILY_USAGE_FILE, {})
    today = datetime.now(EASTERN).strftime("%Y-%m-%d")
    month = today[:7]
    if data.get("date") != today:
        data["date"] = today
        data["count"] = 0
    if data.get("month") != month:
        data["month"] = month
        data["month_count"] = 0
    return data

def fetch_tavily(query: str, secrets: dict[str, Any], config: dict[str, Any], since_dt: datetime | None = None, limit: int = 8, topic: str = "news",
                 terms: list[str] | None = None) -> list[dict[str, Any]] | None:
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
    if state.NO_WRITE:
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
        if not state.NO_WRITE:
            usage["count"] += 1
            usage["month_count"] += 1
            _write_json(state.TAVILY_USAGE_FILE, usage)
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

def exa_usage_today() -> dict[str, Any]:
    """EXA usage tracker: daily count (resets at midnight ET) + monthly count.
    Both caps are enforced so the free ~1,000/month plan is never blown."""
    data = _read_json(state.EXA_USAGE_FILE, {})
    today = datetime.now(EASTERN).strftime("%Y-%m-%d")
    month = today[:7]
    if data.get("date") != today:
        data["date"] = today
        data["count"] = 0
    if data.get("month") != month:
        data["month"] = month
        data["month_count"] = 0
    return data


def fetch_exa(query: str, secrets: dict[str, Any], config: dict[str, Any], since_dt: datetime | None = None, limit: int = 6, with_text: bool = False,
              category: str = "news") -> list[dict[str, Any]] | None:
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
    if state.NO_WRITE:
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
        if not state.NO_WRITE:
            usage["count"] += 1
            usage["month_count"] += 1
            _write_json(state.EXA_USAGE_FILE, usage)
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
            since_lbl = since_dt.strftime("%Y-%m-%d %H:%M") if since_dt else "none"
            print(f"  [exa] dropped {dropped} stale/undated result(s) "
                  f"(delta window starts {since_lbl}).")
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
def deepseek_key(secrets: dict[str, Any] | None, config: dict[str, Any] | None) -> str:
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


def deepseek_enabled(secrets: dict[str, Any] | None, config: dict[str, Any] | None, source_key: str = "deepseek_search") -> bool:
    """Is this DeepSeek source switched on AND usable?"""
    if not ((config or {}).get("sources", {}) or {}).get(source_key, True):
        return False
    return bool(deepseek_key(secrets, config))




def deepseek_usage_today() -> dict[str, Any]:
    """
    DeepSeek usage tracker.

    `count` / `month_count` are BILLABLE requests: a search that returns an
    empty results array is free, so it must not consume budget. `attempts` (all
    calls) and `fetch_count` (Fetch API pages) are informational.
    """
    data = _read_json(state.DEEPSEEK_USAGE_FILE, {})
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

# How many article pages a single run may open just to recover a publish date.
# A plain GET per undated-but-relevant find, so it is free, but it must stay
# bounded: a pathological run must not crawl 100 pages.
_PAGE_DATE_BUDGET = 12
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
    if state._PAGE_DATE_USED >= _PAGE_DATE_BUDGET:
        return ""
    text = str(url or "")
    if not text.startswith(("http://", "https://")):
        return ""
    state._PAGE_DATE_USED += 1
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


def deepseek_hk_code(meta: dict[str, Any] | None, ticker: str = "") -> str:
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


def deepseek_press_site(now: datetime | None = None) -> str:
    """Rotate the press outlet by day so every paper gets a turn."""
    now = now or datetime.now(EASTERN)
    return DEEPSEEK_PRESS_SITES[now.timetuple().tm_yday % len(DEEPSEEK_PRESS_SITES)]

def fetch_deepseek_search(query: str, secrets: dict[str, Any], config: dict[str, Any], since_dt: datetime | None = None, limit: int = 10,
                          terms: list[str] | None = None, lang: str | None = None, ori_question: str | None = None,
                          require_date: bool | None = None, event_terms: tuple[str, ...] | list[str] | None = None) -> list[dict[str, Any]] | None:
    """
    One DeepSeek Search request.

    Returns a list of items, or None on a hard failure / when a cap is reached
    (None - NOT [] - so the caller does not advance that source's delta past a
    window that was never searched). Empty results return [] (and are free).

    `require_date` defaults to "yes when there is a delta window": an undated
    news hit cannot be proven fresh, so it is dropped rather than risk pushing a
    recycled story. Discovery passes since_dt=None (profile pages are undated).
    """
    key = deepseek_key(secrets, config)
    if not key:
        return []
    if state._DEEPSEEK_EXHAUSTED:
        return None
    if state.NO_WRITE:
        print("  [deepseek] --no-write/--dry-run: skipping the paid search "
              "(no requests used).")
        return None
    daily_cap = _cfg_int(config, "deepseek_max_daily_searches",
                         DEEPSEEK_MAX_DAILY_SEARCHES)
    monthly_cap = _cfg_int(config, "deepseek_max_monthly_searches",
                           DEEPSEEK_MAX_MONTHLY_SEARCHES)
    usage = deepseek_usage_today()
    if usage.get("count", 0) >= daily_cap:
        if not state._CHEAP_CAP_WARNED:
            print(f"  [warn] DeepSeek Search daily cap ({daily_cap}) reached - "
                  f"skipping (delta not advanced).")
            state._CHEAP_CAP_WARNED = True
        return None
    if usage.get("month_count", 0) >= monthly_cap:
        if not state._CHEAP_CAP_WARNED:
            print(f"  [warn] DeepSeek Search monthly cap ({monthly_cap}) reached - "
                  f"skipping (delta not advanced).")
            state._CHEAP_CAP_WARNED = True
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
            state._DEEPSEEK_EXHAUSTED = True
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
        _write_json(state.DEEPSEEK_USAGE_FILE, usage)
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
        if is_junk_url(url) or is_junk_content(title):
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
        since_lbl = since_dt.strftime("%Y-%m-%d %H:%M") if since_dt else "none"
        print(f"  [deepseek] dropped {dropped} stale/undated result(s) "
              f"(delta window starts {since_lbl}).")
    if junk:
        print(f"  [deepseek] dropped {junk} junk-domain/quote-page result(s).")
    if dropped_event:
        print(f"  [deepseek] dropped {dropped_event} result(s) with no event "
              f"word (profile/quote pages).")
    return items


def fetch_deepseek_page(url: str, secrets: dict[str, Any], config: dict[str, Any]) -> str:
    """
    Fetch one page as Markdown through the DeepSeek Fetch API.

    Used by discovery to read the company's OWN website: the Search API already
    surfaces those pages, but their content is what names the brands and
    subsidiaries that a registry search never lists. One call per discovery
    (monthly per ticker), $0.75/1,000 successful fetches.
    """
    key = deepseek_key(secrets, config)
    if not key or state._DEEPSEEK_EXHAUSTED or state.NO_WRITE:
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
            state._DEEPSEEK_EXHAUSTED = True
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
            _write_json(state.DEEPSEEK_USAGE_FILE, usage)
        except Exception:
            pass
    return content
