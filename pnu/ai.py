"""OpenAI-compatible LLM chat wrapper, batched news analysis, event regrouping, and translation."""

from __future__ import annotations

from datetime import datetime
import json
import re
import sys
import time
from typing import Any

import requests

from pnu import state
from pnu.config import (
    DEFAULT_AI_BASE,
    DEFAULT_AI_MODEL,
    EASTERN,
    portfolio_brief,
    relevance_test_prompt,
)
from pnu.dates import _normalize_pub
from pnu.db import (
    SEMANTIC_DEDUP_HISTORY,
    _domain_of,
    get_recent_macro_titles,
    get_recent_pushed_titles,
    get_recent_stored_titles,
)
from pnu.dedup import is_chinese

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


def _chat(base: str, model: str, key: str, system: str, user: str, timeout: int = 60, allow_ai: bool = False) -> str | None:
    """One chat completion call with retry for transient failures."""
    # --no-write (and therefore --dry-run) must not SPEND either. Tavily and EXA
    # already refuse, but the AI call did not, so the "free" test command was the
    # most expensive thing in the system - while GUIDE-NEWS.md promised it makes
    # no paid calls. Returning None puts the caller on its fail-closed path,
    # unless a read-only AI preview mode (--dry-run --regroup-events) opts in.
    if state.NO_WRITE and not allow_ai:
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
    last_exc: object = None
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
def ai_analyze(items: list[dict[str, Any]], config: dict[str, Any], secrets: dict[str, Any], meta_map: dict[str, Any], conn: Any = None, run_start: str | None = None,
               prompt_mode: str | None = None, prompt_extra: str = "") -> list[dict[str, Any]]:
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

    by_ticker: dict[str, list[dict]] = {}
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
                norm_t = t.split("  [", 1)[0].strip().lower()
                if norm_t and norm_t not in seen_h:
                    seen_h.add(norm_t)
                    history.append(t)
            history = history[:SEMANTIC_DEDUP_HISTORY + 15]
        elif conn and mode == "ticker":
            # Also include recent stored (unpushed) archive rows such as SEC
            # filings (e.g. Form 144 stored at score 4) so secondary echoes
            # from Investing.com / Minichart days later are recognized as the
            # same event rather than re-stored as fresh duplicates.
            seen_h = {t.split("  [", 1)[0].strip().lower() for t in history}
            for t in get_recent_stored_titles(conn, ticker, days=7, limit=10):
                norm_t = t.split("  [", 1)[0].strip().lower()
                if norm_t and norm_t not in seen_h:
                    seen_h.add(norm_t)
                    history.append(t)
            history = history[:SEMANTIC_DEDUP_HISTORY + 10]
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

def regroup_events(conn: Any, ticker: str | None = None, dry_run: bool = True, config: dict[str, Any] | None = None, secrets: dict[str, Any] | None = None,
                   max_rows: int = 60) -> tuple[list[dict[str, Any]], list[Any], str]:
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
    params: tuple[Any, ...] = ()
    if ticker:
        sql += " WHERE ticker=?"
        params = (ticker,)
    sql += " ORDER BY first_seen DESC"
    rows = conn.execute(sql, params).fetchall()
    by_ticker: dict[str, list[Any]] = {}
    for r in rows:
        by_ticker.setdefault(r[1], []).append(r)

    base = config.get("ai_base_url") or DEFAULT_AI_BASE
    model = config.get("ai_model") or DEFAULT_AI_MODEL
    groups: list[dict[str, Any]] = []
    victims: list[Any] = []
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

def translate_titles(texts: list[str], config: dict[str, Any], secrets: dict[str, Any], chunk: int = 25) -> list[str]:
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


def translate_stored_news(conn: Any, config: dict[str, Any], secrets: dict[str, Any], limit: int = 200, pushed_only: bool = False,
                          ticker: str | None = None, dry_run: bool = False) -> tuple[int, int]:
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
