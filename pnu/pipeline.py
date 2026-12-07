"""Schedule guard, CLI dispatch, main pipeline orchestration, and crash recording."""

from datetime import datetime, time as dtime, timedelta
import errno
import json
import os
import sqlite3
import sys
from typing import Any

from pnu import state
from pnu.adhoc import (
    ADHOC_DEFAULT_DAYS,
    adhoc_scan,
)
from pnu.ai import (
    ai_analyze,
    regroup_events,
    translate_stored_news,
    translate_titles,
)
from pnu.config import (
    DEEPSEEK_CORP_DAYS,
    DEEPSEEK_CORP_TERMS,
    DEEPSEEK_PRESS_DAYS,
    DEEPSEEK_PRESS_TERMS,
    DELTA_OVERLAP_HOURS,
    EASTERN,
    EASTMONEY_MAX_QUERIES,
    EXA_MIN_FREE_ITEMS,
    EXA_PER_TICKER_DEFAULT,
    GLOBAL_MARKETS_DEFAULT,
    MAX_NEWS_AGE_HOURS,
    SECTOR_WATCH_DEFAULT,
    TAVILY_MIN_FREE_ITEMS,
    US_SYMBOL_RE,
    is_junk_content,
)
from pnu.dates import _parse_pub
from pnu.db import (
    PSEUDO_TICKERS,
    _db,
    _hash_of,
    acquire_run_lock,
    delete_news_item,
    get_last_fetched,
    insert_news,
    list_news,
    persist_push_state,
    promote_run,
    promote_stale_staging,
    prune_db,
    prune_staging,
    prune_unconfigured_tickers,
    rescue_failed_deliveries,
    rescue_orphans,
    set_last_fetched,
    update_news_ai,
)
from pnu.dedup import (
    _host_of,
    _print_duplicate_groups,
    _readonly_db,
    _term_in_text,
    dedupe_same_story,
    is_junk_host,
    purge_duplicates,
    wire_subject_key,
)
from pnu.discovery import (
    ensure_company_meta,
    load_lookup,
    prune_unconfigured_lookup,
)
from pnu.fetchers.china import (
    fetch_baidu_news,
    fetch_eastmoney_724,
    fetch_eastmoney_search,
    fetch_guba,
    fetch_sina_724,
)
from pnu.fetchers.hkex import fetch_hkex_filings
from pnu.fetchers.rss import (
    GOOGLE_NEWS_EDITIONS_ZH,
    fetch_google_news_zh,
    fetch_rss,
    fetch_seeking_alpha_rss,
    fetch_yahoo_rss,
    google_news_url,
    substack_query_for_ticker,
)
from pnu.fetchers.search import (
    deepseek_corp_query,
    deepseek_hk_code,
    deepseek_hk_query,
    deepseek_key,
    deepseek_name,
    deepseek_press_query,
    deepseek_press_site,
    deepseek_ticker_query,
    deepseek_usage_today,
    exa_usage_today,
    fetch_deepseek_search,
    fetch_exa,
    fetch_tavily,
    tavily_usage_today,
)
from pnu.fetchers.sec import (
    fetch_sec_filings,
    sec_validate_due,
    validate_sec_tickers,
)
from pnu.history import (
    append_run_record,
    maybe_send_quiet_heartbeat,
    source_health_warnings,
)
from pnu.macro import (
    analyze_macro,
    collect_macro_items,
    collect_sector_watch,
    format_global_markets,
    format_macro,
    format_sector_watch,
    is_sector_regulation,
    news_tier,
    purge_macro_noise,
    wants_macro_tier,
)
from pnu.relevance import (
    build_en_terms,
    build_zh_terms,
    ingest_items,
    passes_relevance,
    resolve_relevance,
)
from pnu.state import (
    _cfg_int,
    _write_json,
    load_config,
    load_secrets,
)
from pnu.telegram import (
    build_snapshot,
    format_digest,
    push_decision_counts,
    select_push_items,
    send_telegram,
)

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
def _dispatch_cli() -> None:
    """Handle single-purpose CLI flags (exits directly when a flag matches)."""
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
            scan = sqlite3.connect(f"file:{state.DB_FILE}?mode=ro", uri=True, timeout=30)
            # Match on the URL, not on a pre-stripped host: is_junk_host() runs
            # its own _host_of(), so handing it a bare host re-parsed it as a
            # path and matched nothing.
            victims = [(r[0], r[1], r[2], _host_of(r[3]), r[4]) for r in scan.execute(
                "SELECT id, ticker, source, url, pushed FROM news")
                if is_junk_host(r[3])]
            scan.close()
        except sqlite3.Error as exc:
            print(f"  [purge-domains] cannot read {state.DB_FILE}: {exc}")
            sys.exit(1)
        if not victims:
            print("  [purge-domains] no junk-domain rows found - nothing to do.")
            sys.exit(0)
        counts: dict[Any, int] = {}
        for _, _, _, host, pushed in victims:
            counts[(host, pushed)] = counts.get((host, pushed), 0) + 1
        print(f"  [purge-domains] {len(victims)} row(s) on junk domains:")
        for (host, pushed), n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"    {'PUSHED' if pushed else '      '}  {host:40} {n}")
        if state.NO_WRITE:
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
        if state.NO_WRITE:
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
        dry = "--dry-run" in sys.argv or state.NO_WRITE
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
        if state.NO_WRITE and not preview:
            print("  [purge] --no-write set - nothing deleted.")
            sys.exit(0)
        conn = _readonly_db() if preview else _db()
        rules: dict[str, set[Any]] = {"low_score": set(), "off_topic_macro": set(),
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
        dry = "--dry-run" in sys.argv or state.NO_WRITE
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
        out: dict[str, dict[str, Any]] = {}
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
        dry = ("--purge-macro-noise-dry" in sys.argv) or state.NO_WRITE
        if dry and not os.path.exists(state.DB_FILE):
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
        if state.NO_WRITE and not os.path.exists(state.DB_FILE):
            print(json.dumps({"ok": True, "translated": 0, "considered": 0,
                              "pushed_only": pushed_only, "ticker": ticker_arg},
                             ensure_ascii=False))
            sys.exit(0)
        conn = _readonly_db() if state.NO_WRITE else _db()
        n, considered = translate_stored_news(
            conn, config, secrets, limit=limit, pushed_only=pushed_only,
            ticker=ticker_arg, dry_run=state.NO_WRITE)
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
        if state.NO_WRITE and not os.path.exists(state.DB_FILE):
            print("[]")
            sys.exit(0)
        conn = _readonly_db() if state.NO_WRITE else _db()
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
        if state.NO_WRITE:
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



def _fetch_ticker_sources(
    conn: Any,
    run_tickers: list[str],
    config: dict[str, Any],
    secrets: dict[str, Any],
    src_on: Any,
    wire_cache: dict[str, Any],
    substack_feed_cache: list[Any],
    initial_hours: int,
    run_start: str,
    now_utc_str: str,
    max_news_age_hours: int,
    effective_meta: dict[str, Any],
    all_new: list[dict[str, Any]],
    sector_report: dict[str, Any],
    dropped_report: dict[str, Any],
    source_stats: dict[str, dict[str, Any]],
) -> None:
    """Fetch, filter, and ingest candidate news across all enabled sources per ticker."""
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
        _sector_items: list[dict[str, Any]] = []
        sector_report[ticker] = _sector_items
        ingest_report: dict[str, int] = {}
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
            if state.BACKFILL_HOURS:
                # --lookback-hours: one window for every source, so the run
                # answers "what was published in the last N hours" rather than
                # "what appeared since the previous run".
                since_dt = datetime.now(EASTERN) - timedelta(hours=state.BACKFILL_HOURS)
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
            if state.BACKFILL_HOURS and max_news_age_hours > 0:
                eff_max_age = max(eff_max_age, state.BACKFILL_HOURS + 24)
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



def _run_macro_tiers(
    conn: Any,
    config: dict[str, Any],
    secrets: dict[str, Any],
    effective_meta: dict[str, Any],
    wire_cache: dict[str, Any],
    src_on: Any,
    initial_hours: int,
    run_start: str,
    now_utc_str: str,
    max_news_age_hours: int,
    rescued_macro: list[dict[str, Any]],
    macro_extra: list[str],
    sector_report: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], str | None, str | None, str | None]:
    """Run China macro, global-markets, failed-delivery retry, and sector-watch tiers."""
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

    return (pending, macro_pushed, global_pushed, sector_pushed, retry_stock, macro_digest, global_digest, sector_digest)


def _deliver_digests(
    conn: Any,
    config: dict[str, Any],
    record: dict[str, Any],
    start_time: datetime,
    run_start: str,
    tickers: list[str],
    all_new: list[dict[str, Any]],
    enriched: list[dict[str, Any]],
    pushed: list[dict[str, Any]],
    macro_pushed: list[dict[str, Any]],
    global_pushed: list[dict[str, Any]],
    sector_pushed: list[dict[str, Any]],
    macro_digest: str | None,
    global_digest: str | None,
    sector_digest: str | None,
    pending: dict[str, Any],
    source_stats: dict[str, dict[str, Any]],
    token: str,
    chat_id: str,
    dry_run: bool,
    snapshot: bool,
) -> None:
    """Format and send digests (or manual snapshot), persist push state, heartbeat, and run record."""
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
    state.NO_WRITE = ("--no-write" in sys.argv) or ("--dry-run" in sys.argv)

    # --lookback-hours=N (see BACKFILL_HOURS): read the last N hours from every
    # source instead of the per-source delta. Used to test what the reader
    # "would have received" over a window.
    for _a in sys.argv:
        if _a.startswith("--lookback-hours="):
            try:
                state.BACKFILL_HOURS = max(0.0, float(_a.split("=", 1)[1]))
            except (TypeError, ValueError):
                print(f"  [warn] bad --lookback-hours value: {_a!r} (ignored)",
                      file=sys.stderr)
                state.BACKFILL_HOURS = 0.0
    if state.BACKFILL_HOURS:
        print(f"[lookback] reading the last {state.BACKFILL_HOURS:g} h from every "
              f"source (per-source deltas ignored for this run)")

    _dispatch_cli()

    dry_run = ("--dry-run" in sys.argv) or state.NO_WRITE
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

    record: dict[str, Any] = {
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
    state._RUN_START = start_time
    state._RUN_RECORD = record

    config = load_config()
    if not config:
        if os.path.exists(state.CONFIG_FILE):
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
        if not state.NO_WRITE:
            _write_json(state.SEC_VALIDATE_FILE, {"last": start_time.strftime("%Y-%m-%d")})
    else:
        print("  [sec] coverage check skipped (ran within the last 7 days).")

    secrets = load_secrets()
    token = secrets.get("telegram_bot_token", "")
    chat_id = secrets.get("telegram_chat_id", "")

    # Global retention settings (rolling cleanup).
    state.NEWS_RETENTION_DAYS = max(1, _cfg_int(config, "news_retention_days", state.NEWS_RETENTION_DAYS))
    state.SEEN_RETENTION_DAYS = max(state.NEWS_RETENTION_DAYS, _cfg_int(config, "seen_retention_days", state.SEEN_RETENTION_DAYS))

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
              f"(news > {state.NEWS_RETENTION_DAYS}d, hashes > {state.SEEN_RETENTION_DAYS}d).")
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
    effective_meta: dict[str, Any] = {}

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
    sector_report: dict[str, Any] = {}
    dropped_report: dict[str, Any] = {}
    # Per-source fetched/kept counts, persisted with the run so a source that has
    # gone quiet is visible instead of looking like a quiet news day.
    source_stats: dict[str, dict[str, Any]] = {}

    # Rotate ticker processing order deterministically per run so the last
    # tickers in the list are not permanently disadvantaged if Google News
    # rate-limits late in a run.
    run_tickers = list(tickers)
    if len(run_tickers) > 1:
        rot = (start_time.timetuple().tm_yday + start_time.hour) % len(run_tickers)
        run_tickers = run_tickers[rot:] + run_tickers[:rot]

    _fetch_ticker_sources(
        conn, run_tickers, config, secrets, src_on, wire_cache, substack_feed_cache,
        initial_hours, run_start, now_utc_str, max_news_age_hours,
        effective_meta, all_new, sector_report, dropped_report, source_stats,
    )

    record["new_items"] = len(all_new)
    print(f"  {len(all_new)} new item(s) found (all stored in the news DB).")

    (
        pending, macro_pushed, global_pushed, sector_pushed, retry_stock,
        macro_digest, global_digest, sector_digest,
    ) = _run_macro_tiers(
        conn, config, secrets, effective_meta, wire_cache, src_on,
        initial_hours, run_start, now_utc_str, max_news_age_hours,
        rescued_macro, macro_extra, sector_report,
    )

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
            if state.NO_WRITE:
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
    if not state.NO_WRITE:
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

    _deliver_digests(
        conn, config, record, start_time, run_start, tickers,
        all_new, enriched, pushed, macro_pushed, global_pushed, sector_pushed,
        macro_digest, global_digest, sector_digest, pending, source_stats,
        token, chat_id, dry_run, snapshot,
    )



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
    rec = dict(state._RUN_RECORD) if isinstance(state._RUN_RECORD, dict) else {}
    rec.setdefault("timestamp", now.strftime("%Y-%m-%d %H:%M:%S %Z"))
    # Always define duration_sec, even when there is no start time to measure
    # from (a crash before main() built its record): otherwise the key is simply
    # missing and the row is a different shape from every other row.
    rec.setdefault("duration_sec", None)
    if rec["duration_sec"] is None and state._RUN_START is not None:
        rec["duration_sec"] = round((now - state._RUN_START).total_seconds(), 2)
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
