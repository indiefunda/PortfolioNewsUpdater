"""RSS, Google News (EN/ZH), Yahoo Finance, Seeking Alpha, and Substack fetchers."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo
import sys
import time
import urllib.parse

import feedparser
import requests
from typing import Any

from pnu import state
from pnu.config import (
    EASTERN,
    HEADERS,
    US_SYMBOL_RE,
)
from pnu.dates import _parse_pub
from pnu.dedup import (
    is_chinese,
    normalize_title,
)
from pnu.relevance import (
    PROSE_COLLISION_WORDS,
    is_generic_term,
)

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

# ---------------------------------------------------------------------------
# Ticker-scoped English primary RSS feeds (Yahoo Finance + Seeking Alpha)
# ---------------------------------------------------------------------------
def fetch_yahoo_rss(ticker: str, since_dt: datetime | None = None) -> list[dict[str, Any]] | None:
    """Yahoo Finance per-ticker headline RSS (PR wires, earnings, Nasdaq notices)."""
    sym = str(ticker or "").strip().upper()
    if not sym:
        return []
    url = (f"https://feeds.finance.yahoo.com/rss/2.0/headline"
           f"?s={urllib.parse.quote_plus(sym)}&region=US&lang=en-US")
    return fetch_rss(url, sym, since_dt, source="YahooFinance", lang="en")


def fetch_seeking_alpha_rss(ticker: str, since_dt: datetime | None = None) -> list[dict[str, Any]] | None:
    """Seeking Alpha per-ticker combined RSS (breaking flashes, earnings, transcripts)."""
    sym = str(ticker or "").strip().upper()
    if not sym or not US_SYMBOL_RE.match(sym):
        return []
    url = f"https://seekingalpha.com/api/sa/combined/{urllib.parse.quote_plus(sym)}.xml"
    return fetch_rss(url, sym, since_dt, source="SeekingAlpha", lang="en")

# ---------------------------------------------------------------------------
# RSS / Google News (via feedparser)
# ---------------------------------------------------------------------------


def fetch_rss(url: str, ticker: str, since_dt: datetime | None = None, source: str = "RSS", lang: str = "en") -> list[dict[str, Any]] | None:
    """
    Fetch + parse an RSS/Atom feed. Uses requests (with a timeout!) instead of
    feedparser's own fetch, because feedparser silently returns an empty feed
    on network errors (which used to advance the delta and permanently skip
    that window) and has no timeout (a hung host stalled the whole cron run).

    Returns a list of items, or None on a hard failure (request error,
    non-200, or an unparseable body). A 200 response that is a legitimately
    empty feed returns [] (delta advances - that is really "no news").
    """
    items = []
    is_google = "news.google.com" in url
    # Rate-limit breaker. Google throttles datacenter IPs: measured 2026-11-16
    # to 11-23, 41 x HTTP 429 and 21 source failures in six days, because one run
    # now asks for 3 Chinese names x 2 editions + 1 English query per ticker.
    # Hammering it again immediately only deepens the block, so a 429 pauses the
    # Google feeds for the rest of this run and the delta stays put (the items
    # are retried next run instead of being skipped for ever).
    if is_google:
        if time.time() < state._GOOGLE_COOLDOWN_UNTIL:
            return None
        time.sleep(0.8)          # be polite: fewer calls + wider spacing avoids 429s
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        if is_google and resp.status_code == 429:
            time.sleep(2.0)
            resp = requests.get(url, headers=HEADERS, timeout=20)
        if is_google and resp.status_code == 429:
            state._GOOGLE_COOLDOWN_UNTIL = time.time() + 600
            print("  [warn] Google News rate-limited this IP (429) - pausing "
                  "Google feeds for this run; the window is retried next run.",
                  file=sys.stderr)
        resp.raise_for_status()
        parsed = feedparser.parse(resp.content)

        def _entry_dt(entry):
            t = entry.get("published_parsed") or entry.get("updated_parsed")
            return datetime(t[0], t[1], t[2], t[3], t[4], t[5], tzinfo=ZoneInfo("UTC")) if t else None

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
                pub_dt = datetime(
                    pub_parsed[0], pub_parsed[1], pub_parsed[2],
                    pub_parsed[3], pub_parsed[4], pub_parsed[5],
                    tzinfo=ZoneInfo("UTC"),
                )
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


def google_news_url(query: str, lang: str = "en", edition: tuple[str, str, str] | None = None) -> str:
    """Google News RSS URL. For zh we force Chinese results (hl/gl/ceid)."""
    q = urllib.parse.quote_plus(query)
    if lang == "zh":
        hl, gl, ceid = edition or GOOGLE_NEWS_EDITIONS_ZH[0]
        return (f"https://news.google.com/rss/search?q={q}"
                f"&hl={hl}&gl={gl}&ceid={ceid}")
    return f"https://news.google.com/rss/search?q={q}"


def fetch_google_news_zh(query: str, ticker: str, since_dt: datetime | None, source: str = "GoogleNewsZH", editions: Any = None) -> list[dict[str, Any]] | None:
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


def substack_query_for_ticker(meta: dict[str, Any] | None, en_terms: list[str], ticker: str) -> str:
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
