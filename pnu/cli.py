"""Single-purpose CLI dispatch modes (--dump-*, --purge-*, --rediscover, --adhoc-scan, --translate, --delete-news)."""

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
    regroup_events,
    translate_stored_news,
    translate_titles,
)
from pnu.config import is_junk_content
from pnu.db import (
    _db,
    delete_news_item,
    list_news,
    prune_unconfigured_tickers,
)
from pnu.dedup import (
    _host_of,
    _print_duplicate_groups,
    _readonly_db,
    is_junk_host,
    purge_duplicates,
)
from pnu.discovery import (
    ensure_company_meta,
    load_lookup,
    prune_unconfigured_lookup,
)
from pnu.fetchers.search import (
    deepseek_usage_today,
    exa_usage_today,
    tavily_usage_today,
)
from pnu.macro import (
    is_sector_regulation,
    market_noise,
    purge_macro_noise,
    wants_macro_tier,
)
from pnu.relevance import (
    build_en_terms,
    build_zh_terms,
    passes_relevance,
    resolve_relevance,
)
from pnu.state import (
    load_config,
    load_secrets,
)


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
        include_pushed = "--include-pushed" in sys.argv
        if state.NO_WRITE:
            if not os.path.exists(state.DB_FILE):
                print("  [purge-dups] no database yet - nothing to do.")
                sys.exit(0)
            scan = _readonly_db()
            removed, groups = purge_duplicates(
                scan, ticker=ticker_arg, dry_run=True,
                allow_pushed_victims=include_pushed)
            scan.close()
            _print_duplicate_groups(groups, removed, dry_run=True)
            print("  [purge-dups] --no-write/--dry-run: listed only, nothing deleted.")
            sys.exit(0)
        conn = _db()
        removed, groups = purge_duplicates(
            conn, ticker=ticker_arg, dry_run=False,
            allow_pushed_victims=include_pushed)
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
        if dry and not os.path.exists(state.DB_FILE):
            removed = {}
        else:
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
        threshold, preview = 2, ("--dry-run" in sys.argv)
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
        if preview and not os.path.exists(state.DB_FILE):
            print("  [purge] no database yet - nothing to do.")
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
            if (src or "") not in ("SEC", "HKEX") and (
                is_junk_content(raw) or is_junk_content(en)
            ):
                rules["junk_content"].add(rid)
                continue
            tku = (tk or "").upper()
            if tku == "MACRO":
                if market_noise(text) or not (
                    wants_macro_tier(text, extra=macro_extra)
                    or is_sector_regulation(text)
                ):
                    rules["off_topic_macro"].add(rid)
                elif not pushed and (imp is None or imp <= threshold):
                    rules["low_score"].add(rid)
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
            elif not pushed and (imp is None or imp <= threshold):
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
        if dry and not os.path.exists(state.DB_FILE):
            print("  [regroup] no database yet - nothing to do.")
            sys.exit(0)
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

    if any(a in ("--translate", "--translate-pushed") or a.startswith("--translate=") for a in sys.argv):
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

