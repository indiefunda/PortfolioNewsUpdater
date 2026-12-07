"""Company knowledge base (company_lookup.json) and multi-source brand/subsidiary discovery."""

from datetime import datetime, timedelta
import re
import sys

from pnu import state
from pnu.ai import (
    _chat,
    _parse_json_object,
)
from pnu.config import (
    DEFAULT_AI_BASE,
    DEFAULT_AI_MODEL,
    EASTERN,
    LOOKUP_REFRESH_DAYS,
)
from pnu.db import ticker_is_current
from pnu.dedup import is_chinese
from pnu.fetchers.china import fetch_eastmoney_search
from pnu.fetchers.rss import (
    fetch_rss,
    google_news_url,
)
from pnu.fetchers.search import (
    deepseek_discovery_query,
    deepseek_enabled,
    fetch_deepseek_page,
    fetch_deepseek_search,
    fetch_exa,
    fetch_tavily,
)
from pnu.relevance import (
    GENERIC_NAME_WORDS,
    _LEGAL_SUFFIXES,
    _QUERY_WORDS,
    is_generic_term,
)
from pnu.state import (
    _cfg_int,
    _read_json,
    _write_json,
)
from pnu.telegram import send_telegram

def load_lookup():
    return _read_json(state.COMPANY_LOOKUP_FILE, {})


def save_lookup(data):
    if state.NO_WRITE:
        return
    _write_json(state.COMPANY_LOOKUP_FILE, data)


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
    from typing import Any
    owners: dict[str, dict[str, Any]] = {}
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
    from typing import Any
    out: dict[str, Any] = {}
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
    snippets: list[str] = []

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

    from typing import Any
    today = datetime.now(EASTERN).strftime("%Y-%m-%d")
    entry: dict[str, Any] = {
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
    if persist and (new_subs or new_name) and not state.NO_WRITE:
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
