"""Telegram message transport, HTML formatting, snapshot rendering, and push-selection gates."""

from __future__ import annotations

from datetime import datetime, timedelta
import html
import re
import sys
import urllib.parse

import requests
from typing import Any

from pnu import state
from pnu.config import (
    EASTERN,
    EVENT_REPEAT_WINDOW_DAYS,
    PUSH_MAX_AGE_HOURS,
    TELEGRAM_API,
)
from pnu.dates import (
    _item_age_hours,
    _normalize_pub,
)
from pnu.db import _story_already_pushed
from pnu.dedup import (
    _conflicting_actors,
    _conflicting_symbols,
    _is_stub_title,
    _opposite_polarity,
    _same_story,
    event_key,
    story_tokens,
)
from pnu.state import _cfg_int

def build_snapshot(conn: Any, hours: int = 24, limit: int = 10) -> str | None:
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


def send_telegram(token: str, chat_id: str, message: str, parse_mode: str | None = None) -> tuple[bool, str]:
    """Send a digest. Returns (ok, mode) where mode is 'html' or 'plain'.

    Sent as HTML so links carry a short label instead of a 150-character URL.
    If Telegram rejects the markup (a 400 "can't parse entities"), the chunk is
    re-sent as PLAIN TEXT with the links expanded back to bare URLs - Telegram
    auto-links those, so a formatting mistake degrades the digest rather than
    silencing it. Network/timeout errors do NOT trigger the plain-text fallback
    (which would duplicate a message that Telegram already accepted).
    """
    if state.NO_WRITE or not token or not chat_id:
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
            err_resp = getattr(exc, "response", None)
            status = getattr(err_resp, "status_code", None)
            body = ""
            try:
                body = (getattr(err_resp, "text", None) or "")[:200] if err_resp is not None else ""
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


def html_to_plain(text: Any) -> str:
    """Render an HTML digest as plain text.

    Used as a fallback if Telegram rejects the HTML: a bare URL is still
    auto-linked, so a formatting bug degrades the digest instead of stopping it.
    """
    text = re.sub(r'<a href="([^"]*)"[^>]*>(.*?)</a>', r"\2: \1", text, flags=re.S)
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def append_source_lines(lines: list[str], item: dict[str, Any], indent: str = "    ") -> None:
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


def format_digest(filtered: list[dict[str, Any]], ticker_count: int, stored_count: int = 0, run_label: str | None = None,
                  web_url: str = "") -> str | None:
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


def select_push_items(enriched: list[dict[str, Any]], config: dict[str, Any], conn: Any = None, now: datetime | None = None) -> list[dict[str, Any]]:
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
        key=lambda it: (
            (it.get("importance") or 0),
            0 if _is_stub_title(it.get("title") or it.get("title_en") or "", it.get("source", "")) else 1,
            1 if it.get("lang") == "zh" else 0,
        ),
        reverse=True)

    # (6) Round-robin seat allocation. Within a ticker the order stays by
    # importance, but the digest alternates names so a single stock cannot
    # monopolise it.
    by_ticker: dict[str, list[dict]] = {}
    for it in candidates:
        by_ticker.setdefault(it.get("ticker", ""), []).append(it)
    order = sorted(by_ticker, key=lambda t: (-(by_ticker[t][0].get("importance") or 0), t))

    pushed: list[dict] = []
    counts: dict[str, int] = {}
    pushed_events: set[tuple[str, str]] = set()
    pushed_stories: dict[str, list[tuple[str, set[str]]]] = {}
    progressed = True
    while progressed and len(pushed) < max_digest:
        progressed = False
        for t in order:
            if len(pushed) >= max_digest:
                break
            if counts.get(t, 0) >= max_per_ticker:
                continue
            pool = by_ticker[t]
            chosen = None
            while pool:
                cand = pool.pop(0)
                if cand in pushed:
                    continue
                ev = event_key(cand)
                raw_t = str(cand.get("title") or cand.get("title_en") or "")
                tok = cand.get("_story_tokens") or story_tokens(raw_t)
                dup_in_batch = False
                if ev and (t, ev) in pushed_events:
                    dup_in_batch = True
                elif tok:
                    for prev_title, prev_tok in pushed_stories.get(t, ()):
                        if (_conflicting_symbols(raw_t, prev_title)
                                or _opposite_polarity(tok, prev_tok)
                                or _conflicting_actors(tok, prev_tok)):
                            continue
                        if _same_story(tok, prev_tok):
                            dup_in_batch = True
                            break
                if dup_in_batch:
                    cand["_superseded"] = True
                    continue
                chosen = (cand, ev, raw_t, tok)
                break
            if chosen is None:
                continue
            cand, ev, raw_t, tok = chosen
            pushed.append(cand)
            counts[t] = counts.get(t, 0) + 1
            if ev:
                pushed_events.add((t, ev))
            if tok:
                pushed_stories.setdefault(t, []).append((raw_t, tok))
            progressed = True
    # Anything that was a candidate but found no seat (per-ticker cap or the
    # digest cap) is marked so the run log can account for it.
    seated = {id(it) for it in pushed}
    for it in candidates:
        if id(it) not in seated and not it.get("_superseded"):
            it["_no_seat"] = True
    return pushed


def is_primary_event(item: dict[str, Any]) -> bool:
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


def push_decision_counts(enriched: list[dict[str, Any]]) -> dict[str, int]:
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
