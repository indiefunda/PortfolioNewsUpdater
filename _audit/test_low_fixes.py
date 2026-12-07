#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression suite for all 18 Low / minor bug fixes (L1–L18).

Runs completely offline (no live network, API keys, or VM needed).
"""
import io
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import news_updater as nu
import cloud_manager as cm
import open_web as ow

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
        self._json = json_data
        self.ok = 200 <= status < 300

    def raise_for_status(self):
        if self.status_code >= 400:
            err = nu.requests.HTTPError(f"HTTP {self.status_code}")
            err.response = self
            raise err

    def json(self):
        return self._json if self._json is not None else json.loads(self.text)


print("=== Low fixes — news_updater.py (L1–L12) ===")

# L1: prune_db honors configured news_retention_days for pushed_stories
conn, dbp = make_db()
try:
    day40 = (datetime.now(nu.EASTERN) - timedelta(days=40)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO pushed_stories (ticker, story_key, title, pushed_at) VALUES (?,?,?,?)",
        ("LX", "u:test", "Test", day40))
    conn.commit()
    nu.prune_db(conn, config={"news_retention_days": 60, "event_repeat_window_days": 7})
    kept = conn.execute("SELECT COUNT(*) FROM pushed_stories").fetchone()[0]
    check("L1: prune_db honors configured news_retention_days=60 for pushed_stories",
          kept == 1, f"kept={kept}")
finally:
    cleanup_db(conn, dbp)

# L2: source_health_warnings does not count failed historical runs as silent 0-item runs
hist_l2 = [
    {"source_stats": {"Guba": {"fetched": 0, "kept": 0, "failed": 1}}},
    {"source_stats": {"Guba": {"fetched": 0, "kept": 0, "failed": 0}}},
    {"source_stats": {"Guba": {"fetched": 0, "kept": 0, "failed": 0}}},
]
warns_l2 = nu.source_health_warnings({"Guba": {"fetched": 0, "kept": 0, "failed": 0}},
                                     history=hist_l2, runs=4)
check("L2: source_health_warnings ignores historical runs where source failed",
      warns_l2 == [], repr(warns_l2))
hist_wire = [{"source_stats": {"Eastmoney724": {"fetched": 0, "kept": 0, "failed": 0}}}] * 4
warns_wire = nu.source_health_warnings(
    {"Eastmoney724": {"fetched": 0, "kept": 0, "failed": 0, "wire_items": 200}},
    history=hist_wire, runs=5)
check("L2b: source_health_warnings treats healthy global wire (wire_items > 0) as alive",
      warns_wire == [], repr(warns_wire))

# L3: build_quiet_heartbeat cites 00:00 / 09:15 ET (not stale 09:15 / 17:00 ET)
hb = nu.build_quiet_heartbeat({"timestamp": "2026-12-05 09:15:00 EST", "new_items": 0,
                               "tickers_checked": 3}, 2, [], label="pre-open")
check("L3: build_quiet_heartbeat shows 00:00 / 09:15 ET",
      "00:00 / 09:15 ET" in hb and "17:00 ET" not in hb, hb)

# L4 & L5: parenthesized OR before when:14d & empty EXA guard
pipeline_src = open(os.path.join(ROOT, "pnu", "pipeline.py"), encoding="utf-8").read()
check("L4: GoogleNews EN query parenthesizes multi-part OR before when:14d",
      'en_query = (f"({en_terms_q}) when:14d" if len(parts) > 1' in pipeline_src)
check("L5: per-ticker EXA search guards against empty exa_query",
      bool(re.search(r'exa_query = " "\.join\(zh_terms\[:2\] \+ en_terms\[:1\]\)\.strip\(\)\s+if exa_query:', pipeline_src)))

# L6: adhoc_analyze sorts tied-importance articles newest-first (undated last)
with patch.object(nu, "ai_analyze", side_effect=lambda items, *a, **k: items):
    articles_l6, *_ = nu.adhoc_analyze([
        {"ticker": "LX", "source": "Tavily", "title": "Undated", "published_at": "", "importance": 7},
        {"ticker": "LX", "source": "Tavily", "title": "Older", "published_at": "2026-10-01 10:00:00", "importance": 7},
        {"ticker": "LX", "source": "Tavily", "title": "Newer", "published_at": "2026-11-15 10:00:00", "importance": 7},
    ], "LX", {}, {}, {})
titles_l6 = [a["title_en"] for a in articles_l6]
check("L6: adhoc_analyze sorts tied importance newest -> older -> undated",
      titles_l6 == ["Newer", "Older", "Undated"], repr(titles_l6))

# L7: _chat does not retry HTTP 402; fetch_deepseek_search handles non-dict JSON
calls_402 = []
def _post_402(*a, **k):
    calls_402.append(1)
    return _Resp(status=402, text="Payment Required")
with patch.object(nu.requests, "post", side_effect=_post_402), \
     patch.object(nu.time, "sleep", lambda *a: None):
    out_402 = nu._chat("https://api.deepseek.com", "m", "k", "sys", "usr", allow_ai=True)
check("L7: _chat stops immediately on HTTP 402 (1 attempt, no retry)",
      out_402 is None and len(calls_402) == 1, f"calls={len(calls_402)}")

with tempfile.TemporaryDirectory() as td:
    prev_du, prev_nw = nu.DEEPSEEK_USAGE_FILE, nu.NO_WRITE
    nu.DEEPSEEK_USAGE_FILE, nu.NO_WRITE = os.path.join(td, "ds.json"), False
    try:
        with patch.object(nu.requests, "post", return_value=_Resp(json_data=["not", "a", "dict"])):
            ds_res = nu.fetch_deepseek_search("乐信", {"deepseek_api_key": "k"}, {})
        check("L7: fetch_deepseek_search returns None on non-dict JSON instead of crashing",
              ds_res is None, repr(ds_res))
    finally:
        nu.DEEPSEEK_USAGE_FILE, nu.NO_WRITE = prev_du, prev_nw

# L8: ensure_company_meta handles config["ticker_meta"] = None without AttributeError
with tempfile.TemporaryDirectory() as td:
    prev_lk = nu.COMPANY_LOOKUP_FILE
    nu.COMPANY_LOOKUP_FILE = os.path.join(td, "lk.json")
    try:
        m_l8 = nu.ensure_company_meta("LX", {"tickers": ["LX"], "ticker_meta": None}, {},
                                      persist=False, allow_discovery=False)
        check("L8: ensure_company_meta handles ticker_meta=None", isinstance(m_l8, dict))
    finally:
        nu.COMPANY_LOOKUP_FILE = prev_lk

# L9: fetch_baidu_news html.unescape's href and extracts date from card/URL
baidu_html = (
    '<h3 class="news-title"><a href="https://ex.com/news?a=1&amp;b=2">乐信发布Q3业绩</a></h3>'
    '<span>2026年11月05日 10:00</span>'
)
with patch.object(nu.requests, "get", return_value=_Resp(text=baidu_html)):
    b_rows = nu.fetch_baidu_news("乐信", terms=["乐信"])
check("L9: fetch_baidu_news unescapes &amp; in href and extracts date",
      len(b_rows) == 1 and b_rows[0]["url"] == "https://ex.com/news?a=1&b=2"
      and b_rows[0]["date"] == "2026-11-05", repr(b_rows))

# L10: _host_of does not return 'http' on malformed scheme-bearing URLs
check("L10: _host_of('http://') returns '' (not 'http')",
      nu._host_of("http://") == "" and nu._host_of("https://:bad") == "",
      f"{nu._host_of('http://')!r} / {nu._host_of('https://:bad')!r}")

# L11: discover_company logs a FUTURE retry date (not backdated past date)
buf_l11 = io.StringIO()
with patch.object(sys, "stdout", buf_l11), \
     patch.object(nu, "fetch_rss", return_value=[]):
    nu.discover_company("ZZTEST", {"tickers": ["ZZTEST"], "lookup_refresh_days": 30},
                        {}, existing={}, persist=False)
m_dt = re.search(r"will retry lookup on (\d{4}-\d{2}-\d{2})", buf_l11.getvalue())
today_s = datetime.now(nu.EASTERN).strftime("%Y-%m-%d")
check("L11: discover_company logs future retry date (> today)",
      bool(m_dt) and m_dt.group(1) > today_s, f"logged={m_dt.group(1) if m_dt else None} today={today_s}")

# L12: _guba_article_list & fetch_guba distinguish valid empty board vs missing blob
with patch.object(nu.requests, "get",
                  return_value=_Resp(text='<html><script>var article_list={"re":[]};</script></html>')):
    g_empty = nu.fetch_guba("LU", terms=["陆控"])
with patch.object(nu.requests, "get", return_value=_Resp(text="<html>changed layout</html>")):
    g_broken = nu.fetch_guba("LU", terms=["陆控"])
check("L12: fetch_guba returns [] for valid empty board and None for changed layout",
      g_empty == [] and g_broken is None, f"empty={g_empty!r} broken={g_broken!r}")


print("\n=== Low fixes — cloud_manager, open_web, firestore.rules, open_panel.cmd (L13–L18) ===")

# L13, L14, L15: panel_server + panel/panel.js
http_api_src = open(os.path.join(ROOT, "panel_server", "http_api.py"), encoding="utf-8").read()
gcloud_cli_src = open(os.path.join(ROOT, "panel_server", "gcloud_cli.py"), encoding="utf-8").read()
panel_js_src = open(os.path.join(ROOT, "panel", "panel.js"), encoding="utf-8").read()
check("L13: _deploy_to_vm enforces chmod 600 secrets_local.json and clarifies partial upload failure",
      "chmod 600 secrets_local.json" in http_api_src and "partially copied" in http_api_src)
check("L14: showMsg clears previous timeout before setting new one",
      "clearTimeout(window._msgTimer);" in panel_js_src)
check("L15: panel_already_running uses ProxyHandler({}) and writes panel_url on bind race",
      "ProxyHandler({})" in http_api_src and 'GCLOUD_CANDIDATES: list[str] = [\n    r"$USERPROFILE' in gcloud_cli_src)
with tempfile.TemporaryDirectory() as td:
    prev_cwd = os.getcwd()
    os.chdir(td)
    try:
        os.mkdir("gcloud")
        with patch.object(cm.shutil, "which", return_value=None), \
             patch.dict(os.environ, {"LOCALAPPDATA": "", "USERPROFILE": ""}, clear=False):
            check("L15: _find_gcloud ignores local directory named 'gcloud'",
                  cm._find_gcloud() is None)
    finally:
        os.chdir(prev_cwd)

# L16: open_web.py reads BOM-prefixed config_local.json
with tempfile.TemporaryDirectory() as td:
    prev_u, prev_c = ow.URL_FILE, ow.CONFIG_FILE
    ow.URL_FILE = os.path.join(td, "missing.txt")
    ow.CONFIG_FILE = os.path.join(td, "config_local.json")
    try:
        with open(ow.CONFIG_FILE, "wb") as fh:
            fh.write(b'\xef\xbb\xbf{"web_url": "https://demo.web.app"}')
        check("L16: open_web.web_url() reads UTF-8 BOM config_local.json",
              ow.web_url() == "https://demo.web.app", repr(ow.web_url()))
    finally:
        ow.URL_FILE, ow.CONFIG_FILE = prev_u, prev_c

# L17: firestore.rules checks email_verified == true
rules_txt = open(os.path.join(ROOT, "firestore.rules"), encoding="utf-8").read()
check("L17: firestore.rules enforces request.auth.token.email_verified == true",
      "request.auth.token.email_verified == true" in rules_txt)

# L18: open_panel.cmd uses pure-ASCII BOM strip and keeps CRLF
cmd_raw = open(os.path.join(ROOT, "open_panel.cmd"), "rb").read()
check("L18: open_panel.cmd avoids 6-byte UTF-8 mojibake delims and preserves CRLF",
      b"delims=" not in cmd_raw
      and b'set "URL=http!URL:*http=!"' in cmd_raw
      and (cmd_raw.count(b"\n") - cmd_raw.count(b"\r\n")) == 0)

print("\n" + "=" * 72)
if failures:
    print(f"RESULT: {failures} FAILURE(S)")
    sys.exit(1)
print("RESULT: ALL CHECKS PASSED")
