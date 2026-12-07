#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression suite for all 38 Medium bug fixes (M1–M38).

Runs completely offline (no live network, API keys, or VM needed).
"""
import errno
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import news_updater as nu
import news_web as nw
import cloud_manager as cm

failures = 0


def check(label, ok, detail=""):
    global failures
    if not ok:
        failures += 1
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}"
          + (f"  ({detail})" if detail and not ok else ""))


def make_db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    prev_db, prev_nw = nu.DB_FILE, nu.NO_WRITE
    nu.DB_FILE = path
    nu.NO_WRITE = False
    try:
        conn = nu._db()
    finally:
        nu.DB_FILE = prev_db
        nu.NO_WRITE = prev_nw
    return conn, path


def cleanup_db(conn, path):
    try:
        conn.close()
    except Exception:
        pass
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(path + suffix)
        except OSError:
            pass


class _Resp:
    def __init__(self, status=200, text="", json_data=None):
        self.status_code = status
        self.text = text
        self.content = text.encode("utf-8")
        self._json = json_data
        self.ok = 200 <= status < 300

    def raise_for_status(self):
        if self.status_code >= 400:
            err = nu.requests.HTTPError(f"HTTP {self.status_code}")
            err.response = self
            raise err

    def json(self):
        return self._json if self._json is not None else json.loads(self.text)


print("=== Medium fixes — Core Pipeline & DB (M1–M13, M25) ===")

# M1: midnight wraparound for 00:00 ET
t_pre_midnight = datetime(2026, 12, 4, 23, 59, 59, tzinfo=nu.EASTERN)
check("M1: _run_label recognizes 23:59:59 ET as china-morning",
      nu._run_label(t_pre_midnight) == "china-morning",
      nu._run_label(t_pre_midnight))
guard_ok = True
try:
    nu._schedule_guard(t_pre_midnight)
except SystemExit:
    guard_ok = False
check("M1: _schedule_guard allows 23:59:59 ET without exiting", guard_ok)

# M2: _event_groups transitive chains, cycles, and dup-of-dropped
items_m2 = [
    {"ticker": "LX", "_number": 1, "source": "SEC", "title": "Root", "url": "https://a/1"},
    {"ticker": "LX", "_number": 2, "source": "Tavily", "title": "Mid", "url": "https://a/2",
     "is_dup": True, "_dup_of": 1},
    {"ticker": "LX", "_number": 3, "source": "Exa", "title": "Leaf", "url": "https://a/3",
     "is_dup": True, "_dup_of": 2},
]
canon_m2, drop_m2 = nu._event_groups(items_m2)
check("M2: transitive chain 3->2->1 attaches both copies to root (sources_count=3)",
      len(canon_m2) == 1 and canon_m2[0]["sources_count"] == 3 and len(drop_m2) == 2,
      f"canon={len(canon_m2)} sc={canon_m2[0].get('sources_count') if canon_m2 else None}")

cyc_m2 = [
    {"ticker": "LX", "_number": 1, "title": "A", "is_dup": True, "_dup_of": 2},
    {"ticker": "LX", "_number": 2, "title": "B", "is_dup": True, "_dup_of": 1},
]
canon_c, _ = nu._event_groups(cyc_m2)
check("M2: cycle 1<->2 does not drop both items", len(canon_c) >= 1, len(canon_c))

drop_root_m2 = [
    {"ticker": "LX", "_number": 1, "title": "Irrel", "relevant": False},
    {"ticker": "LX", "_number": 2, "title": "Real", "is_dup": True, "_dup_of": 1},
]
canon_dr, _ = nu._event_groups(drop_root_m2)
check("M2: dup pointing to dropped root is promoted instead of lost",
      len(canon_dr) == 1 and canon_dr[0]["title"] == "Real", repr(canon_dr))

# M3: stale_fiscal_period uses max period end date for comparative headlines
now_m3 = datetime(2026, 11, 15, tzinfo=nu.EASTERN)
check("M3: comparative headline (Q3 2026 vs FY2025) is NOT stale",
      not nu.stale_fiscal_period("LexinFintech Q3 2026 Results: Net Profit Rises From FY2025 Levels",
                                 now=now_m3))
check("M3: comparative headline (Q3 2025 vs Q3 2026) is NOT stale",
      not nu.stale_fiscal_period("Compared to Q3 2025, Qifu Q3 2026 Revenue Jumps 30%",
                                 now=now_m3))
check("M3: genuinely old single-period headline (FY2025 only) IS stale",
      nu.stale_fiscal_period("LexinFintech FY2025 Full Year Results", now=now_m3))

# M4: _parse_pub handles %Y/%m/%d and named US timezones (EDT/PDT)
dt_slash = nu._parse_pub("2026/08/15")
check("M4: _parse_pub parses YYYY/MM/DD at noon ET",
      dt_slash is not None and (dt_slash.year, dt_slash.month, dt_slash.day, dt_slash.hour) == (2026, 8, 15, 12),
      repr(dt_slash))
dt_pdt = nu._parse_pub("Sat, 15 Aug 2026 05:00:00 PDT")
check("M4: _parse_pub converts PDT to ET (+3h -> 08:00 EDT)",
      dt_pdt is not None and dt_pdt.hour == 8, repr(dt_pdt))

# M5: ingest_items exempts SEC and HKEX from is_junk_content and stale_fiscal_period
conn, dbp = make_db()
try:
    all_new_m5 = []
    now_iso = datetime.now(nu.EASTERN).strftime("%Y-%m-%d %H:%M:%S")
    sec_it = {"id": "acc1", "title": "LexinFintech - 6-K: Appointment of Deloitte Touche Tohmatsu LLP FY2024",
              "url": "https://www.sec.gov/Archives/edgar/data/1/1/", "date": now_iso, "lang": "en", "snippet": ""}
    hk_it = {"id": "hk1", "title": "03660.HK: Profit Warning for FY2024",
             "url": "https://www1.hkexnews.hk/listedco/listconews/sehk/2026/1115/1.pdf", "date": now_iso,
             "lang": "en", "snippet": ""}
    nu.ingest_items(conn, all_new_m5, "SEC", [sec_it], "LX", None, 720)
    nu.ingest_items(conn, all_new_m5, "HKEX", [hk_it], "QFIN", None, 720)
    check("M5: SEC LLP & HKEX 03660.HK filings are not dropped by junk/stale_period",
          len(all_new_m5) == 2, f"kept={len(all_new_m5)}")
finally:
    cleanup_db(conn, dbp)

# M6: _EVENT_PERIOD_PATTERNS matches 2Q26 and 2026年二季度
check("M6: 2Q26 -> 2026Q2", nu._event_period("Qifu 2Q26 Results") == "2026Q2",
      nu._event_period("Qifu 2Q26 Results"))
check("M6: 2026年二季度 -> 2026Q2", nu._event_period("乐信2026年二季度财报") == "2026Q2",
      nu._event_period("乐信2026年二季度财报"))

# M7: story_tokens preserves 'up' and 's&p' so ANTONYM_PAIRS and ACTOR_TOKENS fire
check("M7: 'up' vs 'down' triggers _opposite_polarity",
      nu._opposite_polarity(nu.story_tokens("QFIN profit up sharply"),
                            nu.story_tokens("QFIN profit down sharply")))
check("M7: 'S&P' vs 'Moody' triggers _conflicting_actors",
      nu._conflicting_actors(nu.story_tokens("S&P upgrades QFIN credit outlook"),
                             nu.story_tokens("Moody upgrades QFIN credit outlook")))

# M8: rescue_orphans rescues MACRO/GLOBAL; dedupe_same_story tracks superseded staging IDs
conn, dbp = make_db()
try:
    now_s = datetime.now(nu.EASTERN).strftime("%Y-%m-%d %H:%M:%S")
    nu.insert_news(conn, {"ticker": "MACRO", "source": "Eastmoney724", "id": "m8_1",
                          "title": "央行降准", "url": "https://ex/m8", "published_at": now_s,
                          "first_seen": now_s, "lang": "zh", "snippet": ""})
    rescued_m8 = nu.rescue_orphans(conn, {"tickers": ["LX"]})
    check("M8: rescue_orphans recovers unscored MACRO rows",
          any(r["ticker"] == "MACRO" for r in rescued_m8), repr(rescued_m8))

    i1 = {"ticker": "LX", "source": "SEC", "id": "s1", "title": "LexinFintech announces Q3 earnings beat",
          "url": "https://sec.gov/1", "_staging_id": 101}
    i2 = {"ticker": "LX", "source": "Tavily", "id": "s2", "title": "LexinFintech announces Q3 earnings beat",
          "url": "https://ex/2", "_staging_id": 102}
    kept_m8, col_m8 = nu.dedupe_same_story([i1, i2])
    check("M8: dedupe_same_story records collapsed _staging_id on primary",
          col_m8 == 1 and 102 in (kept_m8[0].get("_superseded_staging_ids") or []),
          repr(kept_m8[0].get("_superseded_staging_ids")))
finally:
    cleanup_db(conn, dbp)

# M9: acquire_run_lock does not truncate existing PID on busy lock and separates ENOLCK
with tempfile.TemporaryDirectory() as td:
    prev_base, prev_nw = nu.BASE_DIR, nu.NO_WRITE
    nu.BASE_DIR, nu.NO_WRITE = td, False
    try:
        st1, fh1 = nu.acquire_run_lock()
        st2, fh2 = nu.acquire_run_lock()
        pid_txt = open(os.path.join(td, nu.RUN_LOCK_FILE)).read().strip()
        fh1.close()
        check("M9: contended acquire_run_lock returns busy without wiping PID",
              st1 == "acquired" and st2 == "busy" and pid_txt == str(os.getpid()),
              f"st1={st1} st2={st2} pid={pid_txt!r}")
        import fcntl
        with patch.object(fcntl, "flock", side_effect=OSError(errno.ENOLCK, "no locks")):
            st3, _ = nu.acquire_run_lock()
        check("M9: ENOLCK returns 'unavailable' instead of 'busy'", st3 == "unavailable", st3)
    finally:
        nu.BASE_DIR, nu.NO_WRITE = prev_base, prev_nw

# M10, M11, M12, M13 source & CLI checks
nu_src = open(os.path.join(ROOT, "news_updater.py"), encoding="utf-8").read()
pipeline_src = open(os.path.join(ROOT, "pnu", "pipeline.py"), encoding="utf-8").read()
check("M10: stored_count subtracts this run's pushed items",
      "stored_count = max(0, unpushed_this_run - pushed_this_run)" in pipeline_src)
check("M11: traceback.print_exc() guarded in __main__",
      "try:\n            traceback.print_exc()\n        except Exception:" in nu_src)
check("M13: company rss_feeds handles null and routes through fetch_source",
      'feeds = (config.get("rss_feeds") or {}).get(ticker) or []' in pipeline_src
      and bool(re.search(r'fetch_source\(\s*"RSS",', pipeline_src)))

# M12: --purge-macro-noise --dry-run and --translate --dry-run exit cleanly with JSON
p_pmn = subprocess.run([sys.executable, os.path.join(ROOT, "news_updater.py"),
                        "--purge-macro-noise", "--dry-run"],
                       capture_output=True, text=True, cwd=ROOT)
p_tr = subprocess.run([sys.executable, os.path.join(ROOT, "news_updater.py"),
                       "--translate=5", "--dry-run"],
                      capture_output=True, text=True, cwd=ROOT)
check("M12: --purge-macro-noise --dry-run uses _readonly_db & exits 0 with JSON",
      p_pmn.returncode == 0 and json.loads(p_pmn.stdout.strip()).get("dry_run") is True,
      f"rc={p_pmn.returncode} out={p_pmn.stdout!r}")
check("M12: --translate --dry-run uses _readonly_db & exits 0 with JSON",
      p_tr.returncode == 0 and json.loads(p_tr.stdout.strip()).get("ok") is True,
      f"rc={p_tr.returncode} out={p_tr.stdout!r}")

# M25: push_decision_counts does not misreport veto-overridden or _ai_unavailable items
pdc = nu.push_decision_counts([
    {"push": False, "importance": 7},                        # veto-overridden (pushed!)
    {"push": False, "importance": 1, "_ai_unavailable": True},
    {"push": False, "importance": 3, "_vetoed": True},
])
check("M25: push_decision_counts separates ai_unavailable and ignores veto-overridden",
      pdc == {"ai_unavailable": 1, "vetoed": 1}, repr(pdc))


print("\n=== Medium fixes — Fetchers, Discovery, AI, Macro & Telegram (M14–M24, M26) ===")

# M14: build_en_terms keeps ALL-CAPS brand acronyms and puts short forms before legal name
terms_lvmh = nu.build_en_terms({
    "name_en": "LVMH Moet Hennessy Louis Vuitton SE",
    "aliases_en": ["LVMH"],
    "keywords": ["General", "Luxury"],
})
check("M14: build_en_terms keeps LVMH and places short alias first",
      terms_lvmh and terms_lvmh[0] == "LVMH" and "General" not in terms_lvmh,
      repr(terms_lvmh))
terms_toyota = nu.build_en_terms({"name_en": "Toyota Motor Corporation"})
check("M14: short headline name 'Toyota' ranks ahead of full legal name",
      terms_toyota.index("Toyota") < terms_toyota.index("Toyota Motor Corporation"),
      repr(terms_toyota))

# M15: _fetch_sec_filings_json preserves date-only filed when acceptanceDateTime is absent;
#      fetch_exa uses _pub_before_since for date-only results
today_str = datetime.now(nu.EASTERN).strftime("%Y-%m-%d")
with patch.object(nu, "_sec_ticker_to_cik", return_value="0001708259"), \
     patch.object(nu.requests, "get", return_value=_Resp(json_data={
         "name": "LexinFintech",
         "filings": {"recent": {
             "form": ["6-K"], "filingDate": [today_str], "acceptanceDateTime": [""],
             "accessionNumber": ["0001-26-000001"], "primaryDocument": [""],
         }}})):
    sec_rows = nu._fetch_sec_filings_json(
        "LX", datetime.now(nu.EASTERN).replace(hour=17, minute=0, second=0, microsecond=0))
check("M15: _fetch_sec_filings_json keeps date-only string when acceptanceDateTime missing",
      len(sec_rows) == 1 and sec_rows[0]["date"] == today_str, repr(sec_rows))

with tempfile.TemporaryDirectory() as td:
    prev_exa_f, prev_nw = nu.EXA_USAGE_FILE, nu.NO_WRITE
    nu.EXA_USAGE_FILE, nu.NO_WRITE = os.path.join(td, "exa.json"), False
    try:
        with patch.object(nu.requests, "post", return_value=_Resp(json_data={
            "results": [{"title": "Same-day EXA hit", "url": "https://reuters.com/1",
                         "publishedDate": today_str, "text": "snippet"}]
        })):
            exa_rows = nu.fetch_exa(
                "QFIN", {"exa_api_key": "k"}, {},
                since_dt=datetime.now(nu.EASTERN).replace(hour=17, minute=0, second=0, microsecond=0))
        check("M15: fetch_exa preserves same-day date-only result on evening run",
              len(exa_rows) == 1, repr(exa_rows))
    finally:
        nu.EXA_USAGE_FILE, nu.NO_WRITE = prev_exa_f, prev_nw

# M16: fetch_rss with bozo=True and entries all older than since_dt returns [] not None
old_rss = (
    '<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>'
    '<item><title>Old item</title><link>https://ex.com/1</link>'
    '<pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate></item>'
    '</channel></rss>\x00'   # trailing NUL triggers feedparser bozo=1 with valid entries
)
with patch.object(nu.requests, "get", return_value=_Resp(text=old_rss)):
    rss_res = nu.fetch_rss("https://ex.com/feed", "LX",
                           since_dt=datetime(2026, 1, 1, tzinfo=nu.EASTERN))
check("M16: fetch_rss returns [] (not None) on quiet valid feed with benign bozo",
      rss_res == [], repr(rss_res))

# M17: string-vs-list coercion + discover_brands grounding
merged_m17 = nu._merge_lookup_entry({}, {"subsidiaries_zh": "分期乐"})
check("M17: _merge_lookup_entry treats string value as single item, not chars",
      merged_m17["subsidiaries_zh"] == ["分期乐"], repr(merged_m17["subsidiaries_zh"]))
with patch.object(nu, "_chat", return_value='{"brands_zh": "分期乐", "brands_other": ["HallucinatedBrand"]}'):
    brands_m17 = nu.discover_brands("LX", "乐信", "LexinFintech",
                                    ["乐信旗下分期乐平台推出新产品"], {}, {"ai_api_key": "k"})
check("M17: discover_brands grounds names against snippets and coerces string fields",
      brands_m17 == ["分期乐"], repr(brands_m17))

# M18: prune_cross_ticker_keywords drops ambiguous multi-owner terms instead of dict-order pick
lk_m18 = {
    "AAA": {"name_en": "Alpha Credit Corp", "keywords": ["Credit"]},
    "BBB": {"name_en": "Beta Credit Corp", "keywords": ["Credit"]},
}
nu.prune_cross_ticker_keywords(lk_m18)
check("M18: ambiguous shared keyword dropped from BOTH tickers (not awarded by dict order)",
      lk_m18["AAA"]["keywords"] == [] and lk_m18["BBB"]["keywords"] == [], repr(lk_m18))

# M19: fetch_eastmoney_search handles trailing semicolon JSONP and {"result": null}
with patch.object(nu.requests, "get", return_value=_Resp(text='cb({"result": null});')):
    em_res = nu.fetch_eastmoney_search("乐信", terms=["乐信"])
check("M19: Eastmoney trailing ';' JSONP + result=null returns [] (not None)",
      em_res == [], repr(em_res))

# M20: is_sector_regulation is case-insensitive on ABS
check("M20: is_sector_regulation matches lowercase '消费贷abs发行缩表'",
      nu.is_sector_regulation("消费贷abs发行缩表"))

# M21: _parse_json_array ignores stray brackets outside the JSON array
arr_m21 = nu._parse_json_array('[Note] Here are the results:\n[{"num": 1, "importance": 7}]\n[end]')
check("M21: _parse_json_array parses array surrounded by bracketed prose",
      arr_m21 == [{"num": 1, "importance": 7}], repr(arr_m21))

# M22: _date_from_page handles ISO Z offset, single-digit hour, and skips bad first match
nu._PAGE_DATE_USED = 0
with patch.object(nu.requests, "get", return_value=_Resp(
        text='<script>{"datePublished":"2026-08-15T14:00:00Z"}</script>')):
    d_utc = nu._date_from_page("https://ex.com/utc")
check("M22: _date_from_page converts UTC Z offset -> ET (14:00Z -> 10:00 EDT)",
      d_utc == "2026-08-15 10:00:00", repr(d_utc))
nu._PAGE_DATE_USED = 0
with patch.object(nu.requests, "get", return_value=_Resp(
        text='<p>发布时间：2026年10月30日 9:46</p>')):
    d_1h = nu._date_from_page("https://ex.com/zh1h")
check("M22: _date_from_page parses single-digit Beijing hour 9:46 -> previous day 21:46 EDT",
      d_1h == "2026-10-29 21:46:00", repr(d_1h))

# M23: macro_score / is_macro do not crash on regex metacharacters in extra macro_keywords
sc_m23, _ = nu.macro_score("今日关注(CPI)+特批政策落地", extra=["(CPI)+"])
check("M23: macro_score/is_macro escape regex metacharacters in macro_keywords",
      sc_m23 >= 1 and nu.is_macro("今日中国(CPI)+特批政策落地", extra=["(CPI)+"]))

# M24: Telegram _tg_link escapes quotes, _split_message avoids cutting inside <a>,
#      send_telegram doesn't duplicate on ReadTimeout, preserves plain text, re-splits plain fallback
link_m24 = nu._tg_link('https://ex.com/a?x="1"', 'Test')
check("M24: _tg_link escapes double-quotes in href", '&quot;' in link_m24, link_m24)
big_html = ("x " * 1995) + '<a href="https://example.com/very-long-article-path">Open link</a> tail'
parts_m24 = nu._split_message(big_html)
check("M24: _split_message never splits inside <a>...</a>",
      len(parts_m24) >= 2 and all(p.count("<a ") == p.count("</a>") for p in parts_m24),
      [len(p) for p in parts_m24])

prev_nw = nu.NO_WRITE
nu.NO_WRITE = False
try:
    calls = []
    def _timeout_post(url, timeout=15, data=None):
        calls.append(data)
        raise nu.requests.exceptions.ReadTimeout("timed out")
    with patch.object(nu.requests, "post", side_effect=_timeout_post):
        ok_t, _ = nu.send_telegram("tok", "123", "<b>hi</b>")
    check("M24: send_telegram does NOT send duplicate plain text on ReadTimeout",
          ok_t is False and len(calls) == 1, f"ok={ok_t} calls={len(calls)}")

    calls_plain = []
    def _ok_post(url, timeout=15, data=None):
        calls_plain.append(data)
        return _Resp(200)
    with patch.object(nu.requests, "post", side_effect=_ok_post):
        ok_p, mode_p = nu.send_telegram("tok", "123", "Revenue <guidance> raised", parse_mode="")
    check("M24: parse_mode='' sends text verbatim without stripping <guidance>",
          ok_p and mode_p == "plain" and calls_plain[0]["text"] == "Revenue <guidance> raised",
          repr(calls_plain))
finally:
    nu.NO_WRITE = prev_nw

# M26: fetch_sec_filings edgartools fallback handles since_dt=None without AttributeError
class _FakeFiling:
    filing_date = "2026-11-15"
    form = "6-K"
    company = "LexinFintech"
    accession_no = "0001-26-000002"
    def text(self): return ""

class _FakeCo:
    cik = "1708259"
    def __init__(self, t): pass
    def get_filings(self, form=None): return [_FakeFiling()]

with patch.object(nu, "_fetch_sec_filings_json", side_effect=RuntimeError("boom")), \
     patch.object(nu, "SEC_AVAILABLE", True), \
     patch.object(nu, "set_identity", lambda *a: None, create=True), \
     patch.object(nu, "Company", _FakeCo, create=True):
    ed_rows = nu.fetch_sec_filings("LX", since_dt=None)
check("M26: fetch_sec_filings edgartools fallback handles since_dt=None",
      isinstance(ed_rows, list) and len(ed_rows) == 1, repr(ed_rows))


print("\n=== Medium fixes — Web UI & Management Panel (M27–M38) ===")

# M27: #stats and #auth-controls separated; firebase-boot mounts #gl-signout outside #stats
boot_js = open(os.path.join(ROOT, "web", "firebase-boot.js"), encoding="utf-8").read()
check("M27: news_web.py separates #stats span and #auth-controls span",
      '<span id="stats">Loading…</span><span id="auth-controls"></span>' in nw.PAGE)
check("M27: firebase-boot.js mounts #gl-signout in #auth-controls",
      "getElementById('auth-controls')" in boot_js and "out.id = 'gl-signout'" in boot_js)

# M28: news_web.py resets ticker options and runs sanitizeFilters() before wire()
check("M28: __glSetData clears stale ticker options and sanitizes before wire()",
      "while (sel.options.length > 1) sel.remove(1);" in nw.PAGE
      and "if (!WIRED){ loadFilters(); applyUrlParams(); }\n  sanitizeFilters();\n  if (!WIRED){ wire(); WIRED = true; }" in nw.PAGE)

# M29–M38: cloud_manager.py checks
# M31: _origin_ok accepts IPv6 [::1]:8001, rejects wrong Host port, do_POST enforces JSON Content-Type
class _OriginStub(cm.Handler):
    def __init__(self, host, origin=None, port=8001, ctype=None, path="/api/run_now"):
        self.headers = {"Host": host}
        if origin is not None:
            self.headers["Origin"] = origin
        if ctype is not None:
            self.headers["Content-Type"] = ctype
        self.path = path
        self.server = SimpleNamespace(server_port=port)
        self.sent = None
    def _send_json(self, obj, status=200):
        self.sent = (status, obj)

s_v6 = _OriginStub(host="[::1]:8001", origin="http://[::1]:8001")
check("M31: _origin_ok accepts IPv6 [::1]:8001", cm.Handler._origin_ok(s_v6) is True)
s_badport = _OriginStub(host="127.0.0.1:9999")
check("M31: _origin_ok rejects mismatched Host port",
      cm.Handler._origin_ok(s_badport) is False and s_badport.sent[0] == 403)
s_form = _OriginStub(host="127.0.0.1:8001", ctype="application/x-www-form-urlencoded")
cm.Handler.do_POST(s_form)
check("M31: do_POST rejects non-JSON Content-Type with HTTP 415",
      s_form.sent and s_form.sent[0] == 415, repr(s_form.sent))
s_get_mut = _OriginStub(host="127.0.0.1:8001", path="/api/run_now")
cm.Handler.do_GET(s_get_mut)
check("M31: do_GET rejects /api/run_now with HTTP 405",
      s_get_mut.sent and s_get_mut.sent[0] == 405, repr(s_get_mut.sent))

# M36: _read_json_body rejects non-dict JSON (e.g. "[]")
class _BodyStub:
    def __init__(self, raw):
        b = raw.encode("utf-8")
        self.headers = {"Content-Length": str(len(b))}
        self.rfile = io.BytesIO(b)
data_m36, err_m36 = cm.Handler._read_json_body(_BodyStub("[1, 2, 3]"))
check("M36: _read_json_body rejects JSON array instead of causing AttributeError",
      data_m36 is None and "JSON object" in (err_m36 or ""), repr(err_m36))

# M33 + M30(server): _handle_upload clamps numeric bounds, syncs seen_retention_days, rejects javascript: web_url
with tempfile.TemporaryDirectory() as td:
    prev_b, prev_c, prev_s, prev_w = cm.BASE_DIR, cm.CONFIG_FILE, cm.SECRETS_FILE, cm.WEB_URL_FILE
    cm.BASE_DIR = td
    cm.CONFIG_FILE = os.path.join(td, "config_local.json")
    cm.SECRETS_FILE = os.path.join(td, "secrets_local.json")
    cm.WEB_URL_FILE = os.path.join(td, "web_url.txt")
    with cm._READ_ERR_LOCK:
        cm._READ_ERRORS.clear()
    try:
        class _UpStub(cm.Handler):
            def __init__(self): self.sent = []
            def _send_json(self, obj, status=200): self.sent.append((status, obj))
        with patch.object(cm, "get_project", return_value=None):
            u1 = _UpStub()
            u1._handle_upload({"tickers": ["LX"], "web_url": "javascript:alert(1)"})
            check("M30: _handle_upload rejects javascript: web_url with HTTP 400",
                  u1.sent[-1][0] == 400, repr(u1.sent[-1]))
            u2 = _UpStub()
            u2._handle_upload({"tickers": ["LX"], "news_retention_days": 60,
                               "tavily_min_free_items": 0, "push_min_importance": 999})
            saved_cfg = json.loads(open(cm.CONFIG_FILE, encoding="utf-8").read())
            check("M32/M33: _handle_upload preserves 0, clamps bounds, and syncs seen_retention_days >= 60",
                  saved_cfg["tavily_min_free_items"] == 0
                  and saved_cfg["push_min_importance"] == 10
                  and saved_cfg["seen_retention_days"] >= 60,
                  repr(saved_cfg))
    finally:
        cm.BASE_DIR, cm.CONFIG_FILE, cm.SECRETS_FILE, cm.WEB_URL_FILE = prev_b, prev_c, prev_s, prev_w

# M34: fetch_vm_cron_status returns None when SSH unreachable and avoids duplicate 'inactive'
with patch.object(cm, "find_vm_zone", return_value="us-central1-a"), \
     patch.object(cm, "run_gcloud", side_effect=[(False, "", "ssh err"), (False, "", "ssh err")]):
    check("M34: fetch_vm_cron_status returns None when VM unreachable",
          cm.fetch_vm_cron_status() is None)
with patch.object(cm, "find_vm_zone", return_value="us-central1-a"), \
     patch.object(cm, "run_gcloud", side_effect=[(True, "inactive\n", ""), (True, "", "")]):
    cs = cm.fetch_vm_cron_status()
    check("M34: fetch_vm_cron_status returns single 'inactive' daemon status",
          cs is not None and cs["cron_daemon_active"] == "inactive", repr(cs))

# M37: _ssh_err falls back to stdout when stderr is empty (2>&1)
check("M37: _ssh_err extracts stdout tail when stderr is empty",
      "Traceback" in cm.Handler._ssh_err(False, "Traceback: fail", ""))

# M29, M30(client), M32(client), M35, M38: JS behavior in cloud_manager.HTML
js_m = re.search(r"<script>([\s\S]*?)</script>", cm.HTML).group(1)
check("M29: once() resets _loaded[key] on async Promise rejection",
      "if(res && typeof res.catch === 'function')" in js_m)
check("M30: setWebUrl/openWebApp validate URL via safeHref",
      "WEB_URL = safeHref(raw);" in js_m)
check("M32: load() and uploadConfig() use 0-safe numVal/intField",
      "intField('tavilyMinFree', 4)" in js_m and "numVal(d.config.tavily_min_free_items" in js_m)
check("M35: deleteNews uses NL (not <br><br>) and re-resolves current index",
      "<br><br>" not in js_m and "const curIdx = news.indexOf(n);" in js_m)
check("M38: secret clearing warns via placeholder and confirm()",
      "will clear saved key on upload" in js_m and "You cleared saved secret(s):" in js_m)

print("\n" + "=" * 72)
if failures:
    print(f"RESULT: {failures} FAILURE(S)")
    sys.exit(1)
print("RESULT: ALL CHECKS PASSED")
