"""Read-only ad-hoc deep search for any ticker (panel Deep Search tab)."""

from datetime import datetime, timedelta
import json

from pnu.ai import (
    _chat,
    _parse_json_object,
    ai_analyze,
)
from pnu.config import (
    DEFAULT_AI_BASE,
    DEFAULT_AI_MODEL,
    EASTERN,
    EASTMONEY_MAX_QUERIES,
    is_junk_content,
)
from pnu.dates import (
    _normalize_pub,
    _parse_pub,
    _pub_before_since,
)
from pnu.db import (
    _event_groups,
    story_key,
)
from pnu.dedup import (
    dedupe_same_story,
    is_junk_url,
)
from pnu.discovery import ensure_company_meta
from pnu.fetchers.china import (
    fetch_eastmoney_search,
    fetch_guba,
)
from pnu.fetchers.hkex import fetch_hkex_filings
from pnu.fetchers.rss import (
    fetch_rss,
    fetch_seeking_alpha_rss,
    fetch_yahoo_rss,
    google_news_url,
)
from pnu.fetchers.search import (
    deepseek_enabled,
    deepseek_hk_code,
    deepseek_name,
    fetch_deepseek_search,
    fetch_tavily,
)
from pnu.relevance import (
    build_en_terms,
    build_zh_terms,
    passes_relevance,
    resolve_relevance,
)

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
    from typing import Any
    cost: dict[str, Any] = {"tavily_searches": 0, "ai_calls": 0, "sources": []}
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
