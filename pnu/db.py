"""SQLite persistence: schema/migrations, seen/staging/news/pushed_stories, locking, pruning."""

from __future__ import annotations

from datetime import datetime, timedelta
import base64
import hashlib
import json
import os
import re
import sqlite3
import sys
from typing import Any

from pnu import state
from pnu.config import (
    DB_SIZE_LIMIT_BYTES,
    EASTERN,
    EVENT_REPEAT_WINDOW_DAYS,
    JUNK_GRACE_HOURS,
    JUNK_IMPORTANCE_MAX,
    ORPHAN_MAX_RESCUES,
    ORPHAN_RESCUE_LIMIT,
    PUSH_REPEAT_HISTORY,
    PUSH_REPEAT_JACCARD,
)
from pnu.dedup import (
    _clean_title,
    _conflicting_actors,
    _conflicting_symbols,
    _jaccard,
    _opposite_polarity,
    is_junk_url,
    story_tokens,
)
from pnu.state import _cfg_int

# ---------------------------------------------------------------------------
# SQLite database: dedup ledger + the real news database
# ---------------------------------------------------------------------------
def _db() -> sqlite3.Connection:
    # WAL lets the panel's --dump-news/--dump-lookup read while a run is
    # writing, and a longer busy timeout avoids SQLITE_BUSY mid-run.
    # In --no-write mode we connect to an in-memory DB so even the file
    # itself is never created/touched.
    conn = sqlite3.connect(":memory:", timeout=30) if state.NO_WRITE \
        else sqlite3.connect(state.DB_FILE, timeout=30)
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


def event_key(item: dict[str, Any]) -> str | None:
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


def canonical_url(item: dict[str, Any]) -> str:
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


def story_key(item: dict[str, Any]) -> str:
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


def record_pushed_stories(conn: sqlite3.Connection, items: list[dict[str, Any]], now: datetime | None = None) -> None:
    """Remember the stories just pushed (the repeat AND event gates' memory)."""
    if state.NO_WRITE or conn is None or not items:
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
        cutoff = (now - timedelta(days=state.NEWS_RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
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


def get_last_fetched(conn: sqlite3.Connection, ticker: str, source: str) -> str | None:
    """Return the last-fetched timestamp for this ticker/source, or None."""
    cur = conn.execute(
        "SELECT fetched_at FROM last_fetched WHERE ticker=? AND source=?",
        (ticker, source),
    )
    row = cur.fetchone()
    return row[0] if row else None


def set_last_fetched(conn: sqlite3.Connection, ticker: str, source: str, when: str) -> None:
    """Record that this ticker/source was fetched at 'when' (ISO string)."""
    if state.NO_WRITE:
        return
    conn.execute(
        "INSERT OR REPLACE INTO last_fetched (ticker, source, fetched_at) VALUES (?,?,?)",
        (ticker, source, when),
    )
    conn.commit()


def item_hash(source: str, item_id: Any, title: Any = None) -> str:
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


def is_new(conn: sqlite3.Connection, ticker: str, source: str, item_id: Any, title: Any) -> bool:
    """Return True if this item has not been seen before."""
    h = item_hash(source, item_id, title)
    cur = conn.execute(
        "SELECT 1 FROM seen WHERE ticker=? AND source=? AND item_hash=?",
        (ticker, source, h),
    )
    return cur.fetchone() is None


def mark_seen(conn: sqlite3.Connection, ticker: str, source: str, item_id: Any, title: Any, url: Any) -> None:
    if state.NO_WRITE:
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

def stage_item(conn: sqlite3.Connection, item: dict[str, Any]) -> None:
    """
    Land a fetched item in the STAGING area (not in `news` yet).

    Everything a run finds goes here first; only the canonical item of each
    event is promoted into `news` after the AI has grouped them (see
    promote_run). Written immediately so a crash mid-run loses nothing.
    """
    if state.NO_WRITE:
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
    by_num: dict[tuple[str, object], dict] = {}
    per_ticker_idx: dict[str, int] = {}
    for it in items:
        tk = str(it.get("ticker") or "")
        per_ticker_idx[tk] = per_ticker_idx.get(tk, 0) + 1
        if not it.get("_number"):
            it["_number"] = per_ticker_idx[tk]
        by_num[(tk, it["_number"])] = it
    def _is_dropped_root(cand):
        return (cand.get("relevant") is False
                or (cand.get("is_known") and drop_known))

    dropped: list[dict] = []
    copies: dict[int, list[dict]] = {}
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


def promote_run(conn: sqlite3.Connection, items: list[dict[str, Any]], run_id: str | None = None, tickers: Any = None, staging_ids: list[Any] | None = None) -> tuple[int, int, int]:
    """
    Promote the canonical item of each event into `news`; drop its copies.

    Call this AFTER the AI has grouped the batch and BEFORE update_news_ai (the
    row has to exist for the update to land).
    Returns (promoted, merged_copies, already_delivered).
    """
    if state.NO_WRITE or conn is None or (not items and not staging_ids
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
                     | {int(it["_staging_id"]) for it in (items or [])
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


def promote_stale_staging(conn: sqlite3.Connection, keep_hours: int = 48, current_run_id: str | None = None) -> int:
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
    if state.NO_WRITE or conn is None:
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


def prune_staging(conn: sqlite3.Connection, days: int = 3, promoted_hours: int = 24) -> int:
    """
    Rolling clean-up for the temporary landing area.

    Un-promoted rows are kept for `days` (crash recovery looks for them), while
    rows that were already handled are dropped after `promoted_hours` so the
    staging table stays small.
    """
    if state.NO_WRITE or conn is None:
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


def insert_news(conn: sqlite3.Connection, item: dict[str, Any]) -> None:
    """Store a brand-new item in the news database (raw form, pre-AI)."""
    if state.NO_WRITE:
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


def update_news_ai(conn: sqlite3.Connection, item: dict[str, Any]) -> None:
    """Write the AI-enriched fields (translation, summary, score, ...) back."""
    if state.NO_WRITE:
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


def mark_pushed(conn: sqlite3.Connection, item: dict[str, Any], pushed: bool | int, delivery_failed: bool = False) -> None:
    """Set the pushed flag (1 = went to the Telegram digest) and retry flag."""
    if state.NO_WRITE:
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


def persist_push_state(conn: sqlite3.Connection, pending: dict[str, Any], delivered: set[str], now: datetime | None = None, failed_sections: set[str] | None = None) -> int:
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


def rescue_failed_deliveries(conn: sqlite3.Connection, config: dict[str, Any]) -> list[dict[str, Any]]:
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
              - timedelta(days=state.NEWS_RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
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


def list_news(conn: sqlite3.Connection, ticker: str | None = None, limit: int = 300) -> list[dict[str, Any]]:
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


def delete_news_item(conn: sqlite3.Connection, ticker: str, source: str = "", item_hash: str = "", title: str = "", url: str = "",
                     keep_ledger: bool = False) -> dict[str, Any]:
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
    result: dict[str, Any] = {"deleted": 0, "ledger_removed": 0}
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


def acquire_run_lock() -> tuple[str, Any]:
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
    if state.NO_WRITE:
        return "unavailable", None
    try:
        import errno
        import fcntl  # POSIX only; the updater runs on the Linux VM
    except Exception:
        return "unavailable", None
    try:
        # Open without truncating ("a+") so a contended second process never
        # wipes the active holder's PID before flock fails.
        fh = open(os.path.join(state.BASE_DIR, state.RUN_LOCK_FILE), "a+")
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


def ticker_is_current(ticker: Any, configured: Any) -> bool:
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


def prune_unconfigured_tickers(conn: sqlite3.Connection, configured: Any, dry_run: bool = False) -> dict[str, int]:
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
    removed: dict[str, int] = {}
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


def prune_db(conn: sqlite3.Connection, config: dict[str, Any] | None = None) -> tuple[int, bool]:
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
    if state.NO_WRITE:
        return rows_deleted, vacuumed
    try:
        cfg = config or {}
        news_days = max(1, _cfg_int(cfg, "news_retention_days", state.NEWS_RETENTION_DAYS))
        seen_days = max(news_days, _cfg_int(cfg, "seen_retention_days", state.SEEN_RETENTION_DAYS))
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

        if os.path.exists(state.DB_FILE) and os.path.getsize(state.DB_FILE) > DB_SIZE_LIMIT_BYTES:
            conn.execute("VACUUM")
            vacuumed = True
    except Exception as exc:
        print(f"  [warn] DB prune failed: {exc}", file=sys.stderr)
    return rows_deleted, vacuumed


# ---------------------------------------------------------------------------
# Orphan rescue: recover items a crashed run stored but never pushed
# ---------------------------------------------------------------------------
def rescue_orphans(conn: sqlite3.Connection, config: dict[str, Any]) -> list[dict[str, Any]]:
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
    if state.NO_WRITE or conn is None:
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
              - timedelta(days=state.NEWS_RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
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
    if items and not state.NO_WRITE:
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
# Seen-history for the folded AI dedup
# ---------------------------------------------------------------------------
SEMANTIC_DEDUP_HISTORY = 20


def get_recent_pushed_titles(conn: sqlite3.Connection, ticker: str, limit: int = SEMANTIC_DEDUP_HISTORY) -> list[str]:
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


def get_recent_macro_titles(conn: sqlite3.Connection, ticker: str = "MACRO", days: int = 7,
                            limit: int = SEMANTIC_DEDUP_HISTORY) -> list[str]:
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
