"""Entity matching, alias expansion, relevance gates, and item ingestion."""

import re

from pnu.config import (
    MAX_ZH_TERMS,
    is_junk_content,
)
from pnu.dates import (
    _is_stale_item,
    _normalize_pub,
    _parse_pub,
    _pub_before_since,
    stale_fiscal_period,
)
from pnu.db import (
    is_new,
    mark_seen,
    stage_item,
)
from pnu.dedup import (
    _host_of,
    _term_in_text,
    is_chinese,
    is_junk_url,
    normalize_title,
    recent_stored_titles,
    story_tokens,
    strip_outlet_tail,
)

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
    out: set[str] = set()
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
    candidates: list[tuple[int, int, str]] = []   # (rank, insertion order, term)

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
