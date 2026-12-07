#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression suite for all 36 Critical + High bugs from the full codebase review.

Runs 100% offline with zero network calls or paid API credits.
"""
import base64
import importlib.util
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
from datetime import datetime
from unittest.mock import patch

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_mod(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


nu = load_mod("nu", "news_updater.py")
nw = load_mod("nw", "news_web.py")
cm = load_mod("cm", "cloud_manager.py")

fail = 0


def check(label, cond, detail=""):
    global fail
    if not cond:
        fail += 1
    print(f"  [{'PASS' if cond else 'FAIL'}] {label}"
          + (f"  ({detail})" if detail and not cond else ""))


def make_mem_db():
    prev_nw, prev_db = nu.NO_WRITE, nu.DB_FILE
    nu.NO_WRITE = False
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    nu.DB_FILE = tmp.name
    conn = nu._db()
    nu.NO_WRITE, nu.DB_FILE = prev_nw, prev_db
    return conn, tmp.name


def cleanup_db(conn, path):
    try:
        conn.close()
    except Exception:
        pass
    for suf in ("", "-wal", "-shm"):
        p = path + suf
        if os.path.exists(p):
            os.remove(p)


class _Resp:
    def __init__(self, status=200, text="", json_data=None):
        self.status_code = status
        self.text = text
        self._json = json_data
        self.ok = 200 <= status < 300

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._json if self._json is not None else json.loads(self.text)


print("=== Critical fixes (C1–C6) ===")

# C1: HKEX returns {"result": "null"} on 0 filings -> must return [], not crash
nu._HKEX_STOCKID_CACHE.clear()
with patch.object(nu.requests, "get", side_effect=[
    _Resp(text='cb({"stockInfo":[{"stockId":123,"code":"03660","name":"奇富科技"}]})'),
    _Resp(json_data={"hasNextRow": False, "loadedRecord": 0, "recordCnt": 0, "result": "null"}),
]):
    res = nu.fetch_hkex_filings("QFIN", hk_code="03660")
check("C1: HKEX result='null' returns [] without TypeError", res == [], repr(res))

# C2: news_tier routes is_sector_regulation & custom macro_keywords to 'macro'
for h in ("信也科技Q3国内放款腰斩", "互联网保险十不得负面清单出台",
          "消费贷ABS发行缩表", "线控转向国标正式发布"):
    t = nu.news_tier(h)
    check(f"C2: news_tier routes Sector item -> macro ({h[:14]})", t == "macro", t)
check("C2: news_tier honors extra macro_keywords",
      nu.news_tier("自定义政策词今日落地", extra=["自定义政策词"]) == "macro")

# C3: _TITLE_NOISE_RE preserves hyphenated words like non-GAAP and 1-for-10
t_prof = nu.story_tokens("QFIN non-GAAP profit surges")
t_loss = nu.story_tokens("QFIN non-GAAP loss widens")
check("C3: non-GAAP profit vs loss do not collapse",
      not nu._same_story(t_prof, t_loss) and nu._opposite_polarity(t_prof, t_loss),
      f"{t_prof} vs {t_loss}")
check("C3: _clean_title preserves 1-for-10 & Form 20-F while stripping ' - Reuters'",
      "reverse split" in nu._clean_title("Lufax 1-for-10 reverse split")
      and "annual report" in nu._clean_title("Lufax Form 20-F annual report")
      and "reuters" not in nu._clean_title("Lufax Q3 earnings beat - Reuters")
      and not nu._same_story(nu.story_tokens("Lufax 1-for-10 reverse split"),
                             nu.story_tokens("Lufax 1-for-10 dividend announcement")))

# C4: news_web.py search is case-insensitive
js_match = re.search(r"function match\(it\)\{.*?\n\}", nw.PAGE, re.S).group(0)
node_c4 = subprocess.run(
    ["node", "-e",
     f"var F={{q:'AAPL',ticker:'',status:'',minImp:0,sentiment:''}};\n{js_match}\n"
     "console.log(match({title:'AAPL Q3 Earnings Beat',title_raw:'',summary:''}));"],
    capture_output=True, text=True, check=True)
check("C4: web viewer search matches uppercase F.q='AAPL'",
      node_c4.stdout.strip() == "true", node_c4.stdout.strip())

# C5: cloud_manager.py keeps PKCE gcloud auth login alive and feeds code on stdin
with tempfile.TemporaryDirectory() as td:
    fake_gcloud = os.path.join(td, "fake_gcloud.sh")
    out_code = os.path.join(td, "got_code.txt")
    with open(fake_gcloud, "w", encoding="utf-8") as fh:
        fh.write(
            "#!/usr/bin/env bash\n"
            "echo 'Go to the following link in your browser:'\n"
            "echo 'https://accounts.google.com/o/oauth2/auth?client_id=test'\n"
            "read -r CODE\n"
            f"printf '%s' \"$CODE\" > '{out_code}'\n"
            "exit 0\n"
        )
    os.chmod(fake_gcloud, os.stat(fake_gcloud).st_mode | stat.S_IEXEC)

    class _FakeHandler(cm.Handler):
        def __init__(self, body=None):
            self._body = body or {}
            self.sent = []
        def _send_json(self, obj, status=200):
            self.sent.append((status, obj))
        def _read_json_body(self):
            return self._body, None

    with patch.object(cm, "_find_gcloud", return_value=fake_gcloud), \
         patch.object(cm, "auth_status", side_effect=[
             {"installed": True, "authed": False, "account": None},
             {"installed": True, "authed": True, "account": "u@example.com"},
         ]), \
         patch.object(cm.webbrowser, "open", return_value=True):
        h1 = _FakeHandler()
        h1._handle_auth()
        url_got = h1.sent[-1][1].get("url")
        h2 = _FakeHandler({"code": "4/0AbCdEfGhIjKlMn"})
        h2._handle_auth_code()
    got_code = open(out_code, encoding="utf-8").read() if os.path.exists(out_code) else ""
    check("C5: OAuth PKCE flow captures accounts.google.com URL and writes code to live stdin",
          url_got == "https://accounts.google.com/o/oauth2/auth?client_id=test"
          and got_code == "4/0AbCdEfGhIjKlMn"
          and h2.sent[-1][1].get("ok") is True,
          f"url={url_got} code={got_code} resp={h2.sent[-1]}")

# C6: setup_cloud.sh /etc/cron.d fallback inserts username AFTER 5 schedule fields
sh_txt = open(os.path.join(ROOT, "setup_cloud.sh"), encoding="utf-8").read()
check("C6: setup_cloud.sh does not prepend username before schedule fields",
      'sed "s|^|$USERNAME |"' not in sh_txt and "sed -E" in sh_txt)
p_c6 = subprocess.run(
    ["bash", "-c",
     'USERNAME=alice; printf "00 04 * * 1-5 cd /home/alice && python3\\n" | '
     'sed -E "s|^(([^ ]+ +){5})|\\\\1$USERNAME |"'],
    capture_output=True, text=True, check=True)
check("C6: /etc/cron.d line has username in 6th column",
      p_c6.stdout.strip() == "00 04 * * 1-5 alice cd /home/alice && python3",
      p_c6.stdout.strip())


print("\n=== High fixes — pipeline, CLI & DB (H1–H11) ===")

# H1: Failed Telegram delivery & AI outage retry
conn, dbp = make_mem_db()
try:
    now_s = datetime.now(nu.EASTERN).strftime("%Y-%m-%d %H:%M:%S")
    it_ai = {"ticker": "LX", "source": "Tavily", "id": "h1_ai", "title": "LX AI outage test",
             "url": "https://ex.test/ai", "published_at": now_s, "first_seen": now_s,
             "lang": "en", "snippet": "", "importance": 1, "_ai_unavailable": True}
    nu.insert_news(conn, it_ai)
    nu.update_news_ai(conn, it_ai)
    imp_in_db = conn.execute("SELECT importance FROM news WHERE item_hash=?",
                             (nu._hash_of(it_ai),)).fetchone()[0]
    check("H1: _ai_unavailable leaves importance IS NULL for rescue_orphans",
          imp_in_db is None, repr(imp_in_db))

    it_tg = {"ticker": "LX", "source": "Tavily", "id": "h1_tg", "title": "LX Telegram fail test",
             "title_en": "LX Telegram fail test", "summary": "S", "category": "earnings",
             "importance": 8, "sentiment": "positive", "reason": "R", "impact": "I",
             "url": "https://ex.test/tg", "published_at": now_s, "first_seen": now_s,
             "lang": "en", "snippet": ""}
    nu.insert_news(conn, it_tg)
    nu.update_news_ai(conn, it_tg)
    nu.persist_push_state(conn, {"DIGEST": ([it_tg], [it_tg])}, delivered=set(),
                          failed_sections={"DIGEST"})
    retried = nu.rescue_failed_deliveries(conn, {"tickers": ["LX"]})
    check("H1: failed Telegram section sets delivery_failed=1 and rescue_failed_deliveries recovers it",
          len(retried) == 1 and retried[0]["importance"] == 8 and retried[0]["_delivery_retry"],
          repr(retried))
    nu.persist_push_state(conn, {"DIGEST": (retried, retried)}, delivered={"DIGEST"},
                          failed_sections=set())
    retried_after = nu.rescue_failed_deliveries(conn, {"tickers": ["LX"]})
    check("H1: delivered retry clears delivery_failed and marks pushed=1",
          len(retried_after) == 0, repr(retried_after))
finally:
    cleanup_db(conn, dbp)

# H2: main() does not early-return before maybe_send_quiet_heartbeat / source_stats
pipeline_src = open(os.path.join(ROOT, "pnu", "pipeline.py"), encoding="utf-8").read()
check("H2: 0-new-item early-return block removed before heartbeat/source_stats",
      "if not all_new and not macro_pushed and not global_pushed and not sector_pushed:" not in pipeline_src
      and "maybe_send_quiet_heartbeat(" in pipeline_src)

# H3: NO_WRITE blocks send_telegram and forces dry_run
prev_nw = nu.NO_WRITE
nu.NO_WRITE = True
try:
    with patch.object(nu.requests, "post", side_effect=AssertionError("must not call Telegram")):
        ok_tg, _ = nu.send_telegram("tok", "123", "hello")
    check("H3: send_telegram refuses under NO_WRITE=True", ok_tg is False)
finally:
    nu.NO_WRITE = prev_nw
check("H3: dry_run includes NO_WRITE in main()",
      'dry_run = ("--dry-run" in sys.argv) or state.NO_WRITE' in pipeline_src)

# H4: --dump-news=TICKER matches prefix and does not run live pipeline
p_h4 = subprocess.run(
    [sys.executable, os.path.join(ROOT, "news_updater.py"), "--dump-news=LX", "--no-write"],
    capture_output=True, text=True, timeout=30)
check("H4: --dump-news=LX --no-write exits 0 with JSON array",
      p_h4.returncode == 0 and p_h4.stdout.strip().startswith("["),
      f"rc={p_h4.returncode} out={p_h4.stdout[:80]!r} err={p_h4.stderr[:80]!r}")

# H5: regroup_events passes allow_ai=True so --dry-run --regroup-events works
conn, dbp = make_mem_db()
prev_nw = nu.NO_WRITE
try:
    now_s = datetime.now(nu.EASTERN).strftime("%Y-%m-%d %H:%M:%S")
    for idx in (1, 2):
        conn.execute(
            "INSERT INTO news (ticker, source, lang, item_hash, title_raw, title_en, "
            "importance, pushed, url, published_at, first_seen) "
            "VALUES ('LX','S','en',?,?,?,?,0,?,?,?)",
            (f"h5_{idx}", f"LX Q3 profit jumps copy {idx}", f"LX Q3 profit jumps copy {idx}",
             7, f"https://ex/{idx}", now_s, now_s))
    conn.commit()
    nu.NO_WRITE = True
    check("H5: regular _chat still returns None under NO_WRITE=True",
          nu._chat("https://ex", "m", "k", "s", "u") is None)
    with patch.object(nu.requests, "post", return_value=_Resp(
            json_data={"choices": [{"message": {"content": '{"groups": [[1, 2]]}'}}]})):
        grps, vics, err = nu.regroup_events(conn, dry_run=True, config={},
                                            secrets={"ai_api_key": "k"})
    check("H5: regroup_events works under NO_WRITE=True (dry-run preview)",
          len(grps) == 1 and len(vics) == 1 and not err, f"grps={len(grps)} err={err}")
finally:
    nu.NO_WRITE = prev_nw
    cleanup_db(conn, dbp)

# H6: --purge-junk keeps unpushed HKEX filings, merged-lookup Chinese rows, and macro_keywords rows
with tempfile.TemporaryDirectory() as td:
    db_h6 = os.path.join(td, "news.db")
    cfg_h6 = os.path.join(td, "config_local.json")
    lk_h6 = os.path.join(td, "company_lookup.json")
    with open(cfg_h6, "w", encoding="utf-8") as fh:
        json.dump({"tickers": ["QFIN"], "macro_keywords": ["消费贷贴息"],
                   "ticker_meta": {"QFIN": {"hk_code": "03660"}}}, fh)
    with open(lk_h6, "w", encoding="utf-8") as fh:
        json.dump({"QFIN": {"name_zh": "奇富科技", "aliases_zh": ["360数科"]}}, fh)
    c6 = sqlite3.connect(db_h6)
    prev_db, prev_nw = nu.DB_FILE, nu.NO_WRITE
    nu.DB_FILE, nu.NO_WRITE = db_h6, False
    nu._db().close()
    now_s = datetime.now(nu.EASTERN).strftime("%Y-%m-%d %H:%M:%S")
    c6.execute("INSERT INTO news (ticker,source,lang,item_hash,title_raw,importance,pushed,first_seen) "
               "VALUES ('QFIN','HKEX','zh','hk1','董事會會議日期',7,0,?)", (now_s,))
    c6.execute("INSERT INTO news (ticker,source,lang,item_hash,title_raw,importance,pushed,first_seen) "
               "VALUES ('QFIN','Eastmoney','zh','zh1','奇富科技发布三季度业绩',7,0,?)", (now_s,))
    c6.execute("INSERT INTO news (ticker,source,lang,item_hash,title_raw,importance,pushed,first_seen) "
               "VALUES ('MACRO','Eastmoney724','zh','mc1','最新消费贷贴息通知发布',7,0,?)", (now_s,))
    c6.commit()
    c6.close()
    nu.DB_FILE, nu.NO_WRITE = prev_db, prev_nw
    # Run --purge-junk=preview with BASE_DIR redirected via inline python
    r_h6 = subprocess.run(
        [sys.executable, "-c",
         f"import importlib.util, sys; "
         f"spec=importlib.util.spec_from_file_location('nu','{os.path.join(ROOT, 'news_updater.py')}'); "
         f"nu=importlib.util.module_from_spec(spec); spec.loader.exec_module(nu); "
         f"nu.BASE_DIR={td!r}; nu.DB_FILE={db_h6!r}; nu.CONFIG_FILE={cfg_h6!r}; "
         f"nu.COMPANY_LOOKUP_FILE={lk_h6!r}; nu.SECRETS_FILE={os.path.join(td,'s.json')!r}; "
         f"sys.argv=['nu','--purge-junk=preview']; nu.main()"],
        capture_output=True, text=True, timeout=30)
    check("H6: --purge-junk=preview keeps HKEX filing, lookup-merged zh row, and macro_keywords row",
          r_h6.returncode == 0 and "0 of the stored rows would go" in r_h6.stdout,
          r_h6.stdout.strip()[:200])

# H7: promote_run with staging_ids does not close sibling rows sharing (run_id, ticker)
conn, dbp = make_mem_db()
try:
    rid = "2026-12-05 09:15:00"
    m_it = {"ticker": "MACRO", "source": "S", "id": "m1", "title": "China macro",
            "url": "https://x/m", "lang": "zh", "published_at": rid, "_run_id": rid}
    g_it = {"ticker": "MACRO", "source": "S", "id": "g1", "title": "US Fed",
            "url": "https://x/g", "lang": "en", "published_at": rid, "_run_id": rid}
    nu.stage_item(conn, m_it)
    nu.stage_item(conn, g_it)
    nu.promote_run(conn, [m_it], run_id=None, staging_ids=[m_it["_staging_id"]])
    g_prom = conn.execute("SELECT promoted FROM staging WHERE id=?",
                          (g_it["_staging_id"],)).fetchone()[0]
    check("H7: promoting MACRO staging_id leaves GLOBAL staging row unpromoted (promoted=0)",
          g_prom == 0, f"promoted={g_prom}")
finally:
    cleanup_db(conn, dbp)

# H8: EGM word boundary does not match 'segment'
check("H8: 'segment' is NOT tagged as egm",
      nu.event_key({"title": "LexinFintech Launches New Credit Segment in Mexico"}) is None)
check("H8: real EGM still tagged as egm",
      nu.event_key({"title": "LexinFintech Calls EGM to Approve Privatization"}) == "egm")

# H9: _dup_pair_matches tiny-set guard prevents deleting unrelated rows
r_short = (1, "LX", "S", "en", "LexinFintech Q3 2026 Results", 8, 1, "2026-12-01", "u1")
r_other = (2, "LX", "S", "en", "LexinFintech Announces Insider RSU Exercise and Board Resignation",
           6, 0, "2026-12-02", "u2")
check("H9: _dup_pair_matches does not match 1-token title against unrelated headline",
      not nu._dup_pair_matches(r_short, r_other))

# H10: canonical_url high-bytes, story_key c:/u: unification, d:/u: match, delete_news_item d: cleanup
pb = b"\x08\x13\x22\x20https://reuters.com/article/1234\xd2\x01\x00"
gurl = "https://news.google.com/rss/articles/" + base64.urlsafe_b64encode(pb).decode().rstrip("=")
c_decoded = nu.canonical_url({"url": gurl})
check("H10: canonical_url strips protobuf high bytes",
      c_decoded == "https://reuters.com/article/1234", repr(c_decoded))
check("H10: decoded Google News story_key matches direct URL story_key",
      nu.story_key({"url": gurl}) == nu.story_key({"url": "https://reuters.com/article/1234"}))
conn, dbp = make_mem_db()
try:
    now_dt = datetime.now(nu.EASTERN)
    now_s = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    g_opaque = {"ticker": "LX", "source": "GoogleNews", "id": "gn1",
                "url": "https://news.google.com/rss/articles/OPAQUE123",
                "origin": "https://www.reuters.com",
                "title": "LexinFintech Announces Buyback Expansion",
                "published_at": now_s, "first_seen": now_s, "lang": "en"}
    nu.insert_news(conn, g_opaque)
    nu.record_pushed_stories(conn, [g_opaque], now=now_dt)
    direct = {"ticker": "LX", "source": "Tavily",
              "url": "https://www.reuters.com/markets/lexin-buyback",
              "title": "LexinFintech Announces Buyback Expansion"}
    check("H10: direct Reuters article matches pushed opaque Google News d: key",
          nu._story_already_pushed(conn, direct, now_dt))
    res_del = nu.delete_news_item(conn, "LX", source="GoogleNews",
                                  item_hash=nu._hash_of(g_opaque), keep_ledger=False)
    led_left = conn.execute("SELECT COUNT(*) FROM pushed_stories WHERE ticker='LX'").fetchone()[0]
    check("H10: delete_news_item clears Google News d: ledger entry",
          res_del["deleted"] == 1 and led_left == 0, f"res={res_del} led={led_left}")
finally:
    cleanup_db(conn, dbp)

# H11: dedupe_same_story and _story_already_pushed honor actor & polarity guards
kept_act, col_act = nu.dedupe_same_story([
    {"ticker": "QFIN", "source": "S1", "title": "Citi cuts QFIN price target"},
    {"ticker": "QFIN", "source": "S2", "title": "BofA cuts QFIN price target"},
])
check("H11: dedupe_same_story keeps Citi vs BofA separate", len(kept_act) == 2 and col_act == 0)
kept_pol, col_pol = nu.dedupe_same_story([
    {"ticker": "MACRO", "source": "S1", "title": "Fed to hike rates in September"},
    {"ticker": "MACRO", "source": "S2", "title": "Fed to cut rates in September"},
])
check("H11: dedupe_same_story keeps hike vs cut separate", len(kept_pol) == 2 and col_pol == 0)
conn, dbp = make_mem_db()
try:
    now_dt = datetime.now(nu.EASTERN)
    nu.record_pushed_stories(conn, [{"ticker": "QFIN", "url": "https://a/1",
                                     "title": "Citi cuts QFIN price target"}], now=now_dt)
    check("H11: _story_already_pushed does not block BofA after Citi",
          not nu._story_already_pushed(conn, {"ticker": "QFIN", "url": "https://b/2",
                                              "title": "BofA cuts QFIN price target"}, now_dt))
finally:
    cleanup_db(conn, dbp)


print("\n=== High fixes — relevance, fetchers, AI & macro (H12–H24) ===")

# H12: _formal_symbol_form rejects hyphenated prose and exchange-prefix collisions
check("H12: visa-free rejected for V", not nu._formal_symbol_form("v", "visa-free travel policy"))
check("H12: open-source rejected for OPEN", not nu._formal_symbol_form("open", "open-source ai model"))
check("H12: nyse:lulu rejected for LU", not nu._formal_symbol_form("lu", "nyse:lulu earnings"))
check("H12: nyse:lu accepted for LU", nu._formal_symbol_form("lu", "nyse:lu earnings"))
check("H12: 'open - q3 results' accepted for OPEN", nu._formal_symbol_form("open", "open - q3 results"))

# H13: _latin_name_variants("Tiger Brokers") does not emit "Brokers"
check("H13: 'Brokers' not derived from 'Tiger Brokers'",
      "Brokers" not in nu._latin_name_variants("Tiger Brokers"),
      repr(nu._latin_name_variants("Tiger Brokers")))
check("H13: Interactive Brokers does not match TIGR",
      not nu.mentions_company("interactive brokers reports q3 earnings",
                              ["UP Fintech Holding Limited", "Tiger Brokers"]))

# H14: build_site_domains + passes_relevance url/origin host match
check("H14: build_site_domains normalizes uppercase scheme/host/query",
      nu.build_site_domains({"website": "HTTPS://WWW.Lexin.com/news?a=1"}) == ["lexin.com"])
lu_res = nu.resolve_relevance({"name_en": "Lufax Holding Ltd", "website": "https://www.lu.com"})
check("H14: passes_relevance accepts official origin domain",
      nu.passes_relevance({"ticker": "LU", "source": "GoogleNewsSite",
                           "url": "https://news.google.com/rss/articles/XYZ",
                           "origin": "https://www.lu.com",
                           "title": "2026年第三季度业绩公告", "snippet": ""},
                          None, lu_res) == "company")
check("H14: passes_relevance rejects hulu.com substring against lu.com",
      nu.passes_relevance({"ticker": "LU", "source": "Tavily",
                           "url": "https://hulu.com/news/bundle",
                           "title": "Hulu launches new streaming bundle",
                           "snippet": "Read more at hulu.com"},
                          None, lu_res) != "company")

# H15: ingest_items does not let spam copy poison legitimate copy in same batch
conn, dbp = make_mem_db()
try:
    now_s = datetime.now(nu.EASTERN).strftime("%Y-%m-%d %H:%M:%S")
    lx_res = nu.resolve_relevance({"name_en": "LexinFintech Holdings Ltd", "name_zh": "乐信"})
    all_new, rep = [], {}
    accepted = nu.ingest_items(conn, all_new, "Tavily", [
        {"id": "spam1", "title": "LexinFintech Reports Q3 Results",
         "url": "https://xq84j2k9.top/lexin", "date": now_s, "snippet": ""},
        {"id": "real1", "title": "LexinFintech Reports Q3 Results",
         "url": "https://www.reuters.com/lexin-q3", "date": now_s, "snippet": ""},
    ], "LX", None, 168, relevance_resolved=lx_res, run_start=now_s, report=rep)
    check("H15: spam copy does not poison legitimate Reuters copy",
          accepted == 1 and len(all_new) == 1 and "reuters.com" in all_new[0]["url"],
          f"accepted={accepted} rep={rep}")
finally:
    cleanup_db(conn, dbp)

# H16: seed_lookup_from_config unions lists instead of wiping discovered subsidiaries
lk = {"LX": {"subsidiaries_zh": ["分期乐", "桔子理财", "提钱乐"], "last_updated": "2026-12-01"}}
cfg_h16 = {"tickers": ["LX"], "ticker_meta": {"LX": {"subsidiaries_zh": ["分期乐"]}}}
lk2, _ = nu.seed_lookup_from_config(cfg_h16, lk)
check("H16: seed_lookup_from_config preserves AI-discovered subsidiaries",
      set(lk2["LX"]["subsidiaries_zh"]) == {"分期乐", "桔子理财", "提钱乐"},
      repr(lk2["LX"]["subsidiaries_zh"]))

# H17: resolve_hkex_stock never binds unmatched explicit code & fetch_hkex_filings returns None on error
nu._HKEX_STOCKID_CACHE.clear()
with patch.object(nu.requests, "get", return_value=_Resp(
        text='cb({"stockInfo":[{"stockId":999,"code":"00999","name":"Wrong Co"}]})')):
    check("H17: unmatched explicit hk_code returns None (not wrong stock)",
          nu.resolve_hkex_stock(hk_code="99999") is None)
nu._HKEX_STOCKID_CACHE.clear()
with patch.object(nu.requests, "get", side_effect=RuntimeError("network down")):
    check("H17: network error in HKEX lookup returns None from fetch_hkex_filings",
          nu.fetch_hkex_filings("QFIN", hk_code="03660") is None)

# H18: fetch_sec_exhibit_text skips full-submission 0001...txt files
with patch.object(nu.requests, "get", side_effect=[
    _Resp(json_data={"directory": {"item": [
        {"name": "0001193125-26-123456.txt"},
        {"name": "d123456d8k.htm"},
    ]}}),
    _Resp(text="<html><body>" + ("Material executive change disclosed today. " * 10) + "</body></html>"),
]):
    ex_txt = nu.fetch_sec_exhibit_text("https://www.sec.gov/Archives/edgar/data/1/2/")
check("H18: fetch_sec_exhibit_text skips 0001...txt and reads .htm",
      "Material executive change" in ex_txt, repr(ex_txt[:60]))

# H19: adhoc_collect replaces empty-string ticker from Eastmoney/Tavily/DeepSeekSearch/Guba
now_s = datetime.now(nu.EASTERN).strftime("%Y-%m-%d %H:%M:%S")
with patch.object(nu, "fetch_rss", return_value=[]), \
     patch.object(nu, "fetch_hkex_filings", return_value=[]), \
     patch.object(nu, "fetch_yahoo_rss", return_value=[]), \
     patch.object(nu, "fetch_seeking_alpha_rss", return_value=[]), \
     patch.object(nu, "fetch_guba", return_value=[{"source": "Guba", "ticker": "", "id": "g1",
         "title": "奇富科技发布季报", "url": "https://guba.eastmoney.com/1", "date": now_s, "lang": "zh", "snippet": ""}]), \
     patch.object(nu, "fetch_eastmoney_search", return_value=[{"source": "Eastmoney", "ticker": "", "id": "e1",
         "title": "奇富科技净利润增长", "url": "https://eastmoney.com/1", "date": now_s, "lang": "zh", "snippet": ""}]), \
     patch.object(nu, "fetch_tavily", return_value=[]), \
     patch.object(nu, "fetch_deepseek_search", return_value=[]):
    ac_items, _ = nu.adhoc_collect("QFIN", {"name_zh": "奇富科技", "name_en": "Qfin Holdings"}, {}, {}, days=30)
check("H19: adhoc_collect sets ticker='QFIN' even when fetcher returned ''",
      len(ac_items) == 2 and all(it["ticker"] == "QFIN" for it in ac_items),
      repr([it.get("ticker") for it in ac_items]))

# H20: market_noise keeps CPI/PPI/PCE/rate-cut releases while still dropping tape recaps
for keep_h in (
    "美国10月消费者价格指数CPI同比上涨3.2%",
    "美国9月PCE物价指数同比上涨2.1%",
    "中国11月PPI同比下降2.5%，CPI同比上涨0.2%",
    "央行宣布降息25个基点，消费贷利率下降0.3%，房贷利率下降0.2%",
):
    check(f"H20: market_noise keeps macro release ({keep_h[:18]})", not nu.market_noise(keep_h))
check("H20: market_noise still drops bare index close",
      nu.market_noise("【纳斯达克中国金龙指数收跌1.75%】"))

# H21: translate_stored_news skips English rows and translates Chinese rows
conn, dbp = make_mem_db()
try:
    now_s = datetime.now(nu.EASTERN).strftime("%Y-%m-%d %H:%M:%S")
    for i in range(5):
        conn.execute("INSERT INTO news (ticker,source,lang,item_hash,title_raw,title_en,pushed,first_seen) "
                     "VALUES ('LX','SEC','en',?,?,?,1,?)",
                     (f"en{i}", f"English Headline {i}", f"English Headline {i}", now_s))
    conn.execute("INSERT INTO news (ticker,source,lang,item_hash,title_raw,title_en,pushed,first_seen) "
                 "VALUES ('LX','Eastmoney','zh','zh0','乐信发布季度财报','',0,?)", (now_s,))
    conn.commit()
    called_with = []
    with patch.object(nu, "translate_titles", side_effect=lambda ts, c, s: (called_with.extend(ts), ["Lexin releases quarterly results"])[1]):
        n_tr, n_cons = nu.translate_stored_news(conn, {}, {"ai_api_key": "k"}, limit=3)
    check("H21: translate_stored_news ignores English rows and translates Chinese row",
          n_tr == 1 and n_cons == 1 and called_with == ["乐信发布季度财报"],
          f"n_tr={n_tr} n_cons={n_cons} called={called_with}")
finally:
    cleanup_db(conn, dbp)

# H22: ai_analyze partial-omission fail-closed, string "false" booleans, forward duplicate_of
fake_ai_resp = json.dumps([
    {"number": 1, "relevant": "true", "title_en": "EN blurb", "summary": "s",
     "category": "earnings", "importance": 8, "sentiment": "positive",
     "push": "false", "duplicate_of": 3, "known_event": "false", "reason": "r", "impact": "i"},
    # number 2 deliberately omitted -> must fail closed!
    {"number": 3, "relevant": True, "title_en": "CN original", "summary": "s",
     "category": "earnings", "importance": 9, "sentiment": "positive",
     "push": True, "duplicate_of": None, "known_event": "false", "reason": "r", "impact": "i"},
])
with patch.object(nu, "_chat", return_value=fake_ai_resp):
    enr = nu.ai_analyze([
        {"ticker": "LX", "source": "S1", "title": "t1"},
        {"ticker": "LX", "source": "S2", "title": "t2"},
        {"ticker": "LX", "source": "S3", "title": "t3"},
    ], {}, {"ai_api_key": "k"}, {"LX": {"name_en": "Lexin"}})
check("H22: omitted item #2 fails closed (_ai_unavailable=True, push=False)",
      enr[1].get("_ai_unavailable") is True and enr[1]["push"] is False)
check("H22: string 'false' for push and known_event parses as False",
      enr[0]["push"] is False and enr[0]["is_known"] is False and enr[2]["is_known"] is False)
check("H22: forward duplicate_of #1 -> #3 marks #1 as is_dup=True",
      enr[0]["is_dup"] is True and enr[0]["_dup_of"] == 3 and enr[2]["is_dup"] is False)

# H23: analyze_macro passes prompt_mode='global' for GLOBAL and calls update_news_ai in zero-AI fallback
seen_modes = []
def _spy_ai(items, cfg, sec, meta, conn=None, run_start=None, prompt_mode=None, prompt_extra=None):
    seen_modes.append(prompt_mode)
    return [dict(it, relevant=True, importance=8, push=True, is_dup=False, is_known=False) for it in items]
conn, dbp = make_mem_db()
try:
    rid = "2026-12-05 09:15:00"
    g1 = {"ticker": "MACRO", "source": "S", "id": "gm1", "title": "Fed cuts rates 50bp",
          "url": "https://x/gm1", "lang": "en", "published_at": rid, "_run_id": rid}
    nu.stage_item(conn, g1)
    with patch.object(nu, "ai_analyze", side_effect=_spy_ai):
        nu.analyze_macro([g1], {"macro_translate": True}, {"ai_api_key": "k"}, conn, rid, pseudo="GLOBAL")
    check("H23: analyze_macro passes prompt_mode='global' for GLOBAL",
          seen_modes == ["global"], repr(seen_modes))

    m_z = {"ticker": "MACRO", "source": "S", "id": "mz1", "title": "央行降准50个基点并下调LPR",
           "url": "https://x/mz1", "lang": "zh", "published_at": rid, "_run_id": rid}
    nu.stage_item(conn, m_z)
    nu.analyze_macro([m_z], {"macro_translate": False}, {"ai_api_key": "k"}, conn, rid, pseudo="MACRO")
    imp_z = conn.execute("SELECT importance FROM news WHERE item_hash=?",
                         (nu._hash_of(m_z),)).fetchone()[0]
    check("H23: zero-AI fallback persists importance via update_news_ai", imp_z == 8, repr(imp_z))
finally:
    cleanup_db(conn, dbp)

# H24: _foreign_subject_only / is_macro keeps China policy headlines mentioning US
for ch_h in (
    "美国商务部将多家中国科技企业列入实体清单，升级出口管制",
    "中国财政部宣布对美国商品加征反制关税",
    "金融监管总局发布助贷新规，防范美联储加息外溢风险",
):
    check(f"H24: is_macro keeps China policy w/ US mention ({ch_h[:18]})", nu.is_macro(ch_h))


print("\n=== High fixes — web sync & cloud_manager (H25–H30) ===")

# H25: sync_firestore --reconcile runs when local diff is empty AND deduplicates deletes
with tempfile.TemporaryDirectory() as td:
    db_w = os.path.join(td, "news.db")
    prev_db, prev_nw = nu.DB_FILE, nu.NO_WRITE
    nu.DB_FILE, nu.NO_WRITE = db_w, False
    c_w = nu._db()
    now_s = datetime.now(nu.EASTERN).strftime("%Y-%m-%d %H:%M:%S")
    c_w.execute("INSERT INTO news (id,ticker,source,lang,item_hash,title_raw,importance,pushed,first_seen) "
                "VALUES (1,'LX','S','en','h1','LX news',7,1,?)", (now_s,))
    c_w.commit()
    c_w.close()
    nu.DB_FILE, nu.NO_WRITE = prev_db, prev_nw
    with open(os.path.join(td, "config_local.json"), "w", encoding="utf-8") as fh:
        json.dump({"tickers": ["LX"], "web_allowed_emails": ["a@b.com"]}, fh)

    commits = []
    def _fake_post(url, **kw):
        commits.append(kw["json"]["writes"])
        return _Resp(status=200, json_data={})

    with patch.object(nw, "_fs_token", return_value="tok"), \
         patch.object(nw, "_fs_list_news_ids", return_value=["1", "999"]), \
         patch("requests.post", side_effect=_fake_post):
        # First sync populates manifest (writes doc 1 + meta/status)
        nw.sync_firestore(db_w, "proj", reconcile=False)
        commits.clear()
        # Second sync with NO local changes + reconcile=True must STILL delete remote orphan 999!
        nw.sync_firestore(db_w, "proj", reconcile=True)
    del_paths = [op["delete"] for batch in commits for op in batch if "delete" in op]
    check("H25: --reconcile runs when local diff is empty and deletes remote orphan",
          len(del_paths) == 1 and del_paths[0].endswith("/news/999"), repr(del_paths))

    # Now delete local row 1 and reconcile when remote ALSO still has 1 -> no duplicate delete op!
    c_w = sqlite3.connect(db_w)
    c_w.execute("DELETE FROM news WHERE id=1")
    c_w.commit()
    c_w.close()
    commits.clear()
    with patch.object(nw, "_fs_token", return_value="tok"), \
         patch.object(nw, "_fs_list_news_ids", return_value=["1", "888"]), \
         patch("requests.post", side_effect=_fake_post):
        nw.sync_firestore(db_w, "proj", reconcile=True)
    del_paths2 = [op["delete"] for batch in commits for op in batch if "delete" in op]
    check("H25: --reconcile deduplicates deletes (no duplicate commit for id 1)",
          len(del_paths2) == len(set(del_paths2)) == 2, repr(del_paths2))

# H26: applyMetaEdit parses parenthetical labels from fillMetaEditor
js_fill = re.search(r"function fillMetaEditor\(ticker\)\{.*?\n\}", cm.HTML, re.S).group(0)
js_apply = re.search(r"function applyMetaEdit\(\)\{.*?\n\}", cm.HTML, re.S).group(0)
node_h26 = subprocess.run(
    ["node", "-e",
     "const NL = String.fromCharCode(10);\n"
     "const els = {metaTicker:{value:'QFIN'}, metaEdit:{value:''}, metaEditStatus:{innerHTML:'',textContent:''}, tickerMeta:{value:'{}'}};\n"
     "const $ = id => els[id];\n"
     "const escapeHtml = s => String(s);\n"
     "const showMsg = () => {};\n"
     "global.window = {_effective: {QFIN: {name_zh:'奇富科技', name_en:'Qfin', aliases_zh:['360数科'], aliases_en:['Qifu'], subsidiaries_zh:['奇富借条'], subsidiaries_other:['Fuyou'], website:'https://qfin.com', hk_code:'03660'}}};\n"
     + js_fill + "\n" + js_apply + "\n"
     "fillMetaEditor('QFIN');\n"
     "applyMetaEdit();\n"
     "console.log(els.tickerMeta.value);\n"],
    capture_output=True, text=True, check=True)
parsed_h26 = json.loads(node_h26.stdout)["QFIN"]
check("H26: applyMetaEdit preserves aliases_zh, aliases_en, subsidiaries, and hk_code",
      parsed_h26.get("aliases_zh") == ["360数科"]
      and parsed_h26.get("aliases_en") == ["Qifu"]
      and parsed_h26.get("subsidiaries_zh") == ["奇富借条"]
      and parsed_h26.get("subsidiaries_other") == ["Fuyou"]
      and parsed_h26.get("hk_code") == "03660",
      repr(parsed_h26))

# H27: _read_json clears _READ_ERRORS on recovery & rejects non-dict JSON
with tempfile.TemporaryDirectory() as td:
    p_cfg = os.path.join(td, "config_local.json")
    open(p_cfg, "w", encoding="utf-8").write("{bad json")
    cm._read_json(p_cfg, {})
    had_err = p_cfg in cm._READ_ERRORS
    open(p_cfg, "w", encoding="utf-8").write('["not", "a", "dict"]')
    cm._read_json(p_cfg, {})
    had_type_err = p_cfg in cm._READ_ERRORS
    open(p_cfg, "w", encoding="utf-8").write('{"tickers": ["LX"]}')
    got_ok = cm._read_json(p_cfg, {})
    cleared = p_cfg not in cm._READ_ERRORS
    check("H27: _read_json tracks bad/non-dict JSON and clears _READ_ERRORS once fixed",
          had_err and had_type_err and cleared and got_ok == {"tickers": ["LX"]},
          f"had_err={had_err} had_type_err={had_type_err} cleared={cleared}")

# H28: get_vm_home ignores MOTD noise and never guesses Windows USERNAME on SSH failure
with patch.object(cm, "run_gcloud", return_value=(True, "Welcome to Debian\n/home/alice\n", "")):
    check("H28: get_vm_home extracts clean POSIX path ignoring MOTD",
          cm.get_vm_home("us-east1-b") == "/home/alice")
with patch.object(cm, "run_gcloud", return_value=(False, "", "ssh timeout")):
    check("H28: get_vm_home returns '' on SSH failure instead of local USERNAME",
          cm.get_vm_home("us-east1-b") == "")

# H29: _handle_translate streams JSON via stdin to mktemp (no hardcoded /tmp/nu_texts.json)
captured_tr = {}
def _fake_rg(args, timeout=120, stdin_devnull=False, input_text=None):
    captured_tr["args"] = args
    captured_tr["input"] = input_text
    return True, '{"ok": true, "translations": ["Hello"]}\n', ""

class _TrHandler(cm.Handler):
    def __init__(self, body):
        self._body = body
        self.sent = []
    def _send_json(self, obj, status=200):
        self.sent.append((status, obj))
    def _read_json_body(self):
        return self._body, None

with patch.object(cm, "find_vm_zone", return_value="us-east1-b"), \
     patch.object(cm, "ensure_vm_running", return_value=(True, "")), \
     patch.object(cm, "run_gcloud", side_effect=_fake_rg):
    th = _TrHandler({"texts": ["你好"]})
    th._handle_translate()
cmd_tr = " ".join(captured_tr.get("args") or [])
check("H29: _handle_translate uses mktemp + stdin payload instead of fixed /tmp/nu_texts.json",
      "mktemp" in cmd_tr and "/tmp/nu_texts.json" not in cmd_tr
      and json.loads(captured_tr.get("input") or "{}").get("texts") == ["你好"],
      cmd_tr)

# H30: _handle_delete_news allows '~' for '<TICKER>~SECTOR' rows
captured_del = {}
def _fake_rg_del(args, timeout=120, stdin_devnull=False, input_text=None):
    captured_del["args"] = args
    return True, '{"ok": true, "deleted": 1}\n', ""

with patch.object(cm, "find_vm_zone", return_value="us-east1-b"), \
     patch.object(cm, "run_gcloud", side_effect=_fake_rg_del):
    dh = _TrHandler({"ticker": "QFIN~SECTOR", "source": "Tavily",
                     "item_hash": "abcdef123456", "pushed": 0})
    dh._handle_delete_news()
cmd_del = " ".join(captured_del.get("args") or [])
check("H30: _handle_delete_news preserves 'QFIN~SECTOR' ticker with ~",
      "QFIN~SECTOR|Tavily|abcdef123456" in cmd_del and dh.sent[-1][1].get("ok") is True,
      cmd_del)

# Macro/Global ai_analyze must not overwrite `key` (ai_api_key) with macro history titles
conn_mk, dbp_mk = make_mem_db()
try:
    now_mk = datetime.now(nu.EASTERN).strftime("%Y-%m-%d %H:%M:%S")
    conn_mk.execute(
        "INSERT INTO news (ticker, source, lang, item_hash, title_raw, title_en, "
        "importance, pushed, url, published_at, first_seen) "
        "VALUES ('MACRO','Regulator','zh','m1','央行降准25个基点','PBoC cuts RRR by 25bps',"
        "8,0,'https://ex/m1',?,?)",
        (now_mk, now_mk))
    conn_mk.commit()
    seen_chat_keys = []
    def _spy_chat(base, model, key, system, user, timeout=60, allow_ai=False):
        seen_chat_keys.append(key)
        return '[{"number":1,"relevant":true,"title_en":"PBoC update","summary":"s","category":"regulatory","importance":7,"sentiment":"neutral","push":true,"duplicate_of":null,"known_event":false,"reason":"r","impact":"i"}]'
    with patch.object(nu, "_chat", side_effect=_spy_chat):
        nu.ai_analyze(
            [{"ticker": "MACRO", "source": "Regulator", "lang": "zh",
              "title": "新金融监管规则发布", "url": "https://ex/m2", "date": now_mk}],
            {"tickers": ["LX"]},
            {"ai_api_key": "sk-real-secret-token"},
            {"MACRO": {"name_zh": "中国宏观", "name_en": "China Macro"}},
            conn=conn_mk, run_start=now_mk, prompt_mode="macro",
        )
    check("Macro ai_analyze preserves real ai_api_key when macro history exists (no 401 shadow)",
          seen_chat_keys == ["sk-real-secret-token"], repr(seen_chat_keys))
finally:
    cleanup_db(conn_mk, dbp_mk)

# Regression: YB live duplicate Form 144s, within-batch push dedup, quote-card junk,
# and per-ticker stored history in ai_analyze.
check("event_key extracts form144 across SEC / Investing.com / Minichart (periodless even on 12-31)",
      nu.event_key({"title": "Yuanbao Inc. — Form 144 filed 2026-12-31"}) == "form144"
      and nu.event_key({"title": "Form 144 Yuanbao Inc. for 5 December By Investing.com"}) == "form144"
      and nu.event_key({"title": "Yuanbao Inc. Form 144: Lunar Link Limited proposes sale of 233,007 ADRs - Minichart"}) == "form144")
check("story_tokens strips trailing period on Inc./Ltd. stopwords",
      "inc." not in nu.story_tokens("Form 144 Yuanbao Inc. for 5 December By Investing.com")
      and "inc" not in nu.story_tokens("Form 144 Yuanbao Inc. for 5 December By Investing.com"))

yb_f144_pair = [
    {"ticker": "YB", "source": "Tavily", "lang": "en", "date": "2026-12-07 00:05:00",
     "title": "Form 144 Yuanbao Inc. for 5 December By Investing.com", "url": "https://inv/1"},
    {"ticker": "YB", "source": "GoogleNews", "lang": "en", "date": "2026-12-07 00:05:00",
     "title": "Yuanbao Inc. Form 144: Lunar Link Limited proposes sale of 233,007 ADRs - Minichart",
     "url": "https://gn/1"},
]
yb_kept, yb_col = nu.dedupe_same_story(yb_f144_pair)
check("dedupe_same_story collapses Form 144 Investing.com + Minichart to 1 (keeps Minichart over stub)",
      len(yb_kept) == 1 and yb_col == 1 and "Lunar Link" in yb_kept[0]["title"],
      repr([(x["source"], x["title"]) for x in yb_kept]))

# Within-batch event_key dedup inside select_push_items (even if dedupe_same_story was bypassed)
now_et_yb = datetime.now(nu.EASTERN)
now_s_yb = now_et_yb.strftime("%Y-%m-%d %H:%M:%S")
batch_f144 = [
    {"ticker": "YB", "source": "Tavily", "lang": "en", "published_at": now_s_yb,
     "title": "Form 144 Yuanbao Inc. for 5 December By Investing.com",
     "title_en": "Form 144 Yuanbao Inc. for 5 December By Investing.com",
     "importance": 6, "push": True, "url": "https://inv/2"},
    {"ticker": "YB", "source": "GoogleNews", "lang": "en", "published_at": now_s_yb,
     "title": "Yuanbao Inc. Form 144: Lunar Link Limited proposes sale of 233,007 ADRs - Minichart",
     "title_en": "Yuanbao Inc. Form 144: Lunar Link Limited proposes sale of 233,007 ADRs - Minichart",
     "importance": 6, "push": True, "url": "https://gn/2"},
]
pushed_yb = nu.select_push_items(
    batch_f144, {"push_mode": "all", "push_min_importance": 4, "push_max_per_ticker": 3},
    conn=None, now=now_et_yb)
check("select_push_items pushes at most 1 Form 144 per ticker in same batch (prefers Minichart over stub)",
      len(pushed_yb) == 1 and "Lunar Link" in pushed_yb[0]["title"],
      repr([(x["source"], x["title"]) for x in pushed_yb]))

check("is_junk_content rejects bare quote card 'YB US$11.39 Yuanbao Inc.'",
      nu.is_junk_content("YB US$11.39 Yuanbao Inc.") is True)
check("is_junk_content rejects English Guchacha risk-screening card",
      nu.is_junk_content("Yuanbao (YB) financial risk screening: no red flags | health check 78 points | Guchacha") is True)
check("is_junk_content still keeps real YB news headlines",
      not nu.is_junk_content("Yuanbao Inc. Form 144: Lunar Link Limited proposes sale of 233,007 ADRs - Minichart")
      and not nu.is_junk_content("Yuanbao: Paid To Wait While The Market Ignores The Cash"))

# Per-ticker ai_analyze includes recent stored SEC filing in ALREADY SEEN history
conn_yb, dbp_yb = make_mem_db()
try:
    conn_yb.execute(
        "INSERT INTO news (ticker, source, lang, item_hash, title_raw, title_en, "
        "importance, pushed, first_seen) VALUES (?,?,?,?,?,?,?,?,?)",
        ("YB", "SEC", "en", "h_sec_144", "Yuanbao Inc. — Form 144 filed 2026-12-03",
         "Yuanbao Inc. — Form 144 filed 2026-12-03", 4, 0, now_s_yb),
    )
    conn_yb.commit()
    seen_prompts_yb = []
    def _spy_chat_yb(base, model, key, system, user, timeout=60, allow_ai=False):
        seen_prompts_yb.append(user)
        return '[{"number":1,"relevant":true,"title_en":"Form 144","summary":"s","category":"ownership","importance":5,"sentiment":"neutral","push":false,"duplicate_of":null,"known_event":true,"reason":"r","impact":""}]'
    with patch.object(nu, "_chat", side_effect=_spy_chat_yb):
        nu.ai_analyze(
            [{"ticker": "YB", "source": "Tavily", "lang": "en",
              "title": "Form 144 Yuanbao Inc. for 5 December By Investing.com",
              "url": "https://inv/3", "date": now_s_yb}],
            {"tickers": ["YB"]}, {"ai_api_key": "sk-test"},
            {"YB": {"name_zh": "元保", "name_en": "Yuanbao Inc."}},
            conn=conn_yb, run_start=now_s_yb,
        )
    check("Ticker ai_analyze includes recent stored SEC filing in ALREADY SEEN prompt",
          bool(seen_prompts_yb) and "Form 144 filed 2026-12-03" in seen_prompts_yb[0])
finally:
    cleanup_db(conn_yb, dbp_yb)

# Regression: Simply Wall St fair-value template, Wang Yi diplomacy/Xinwen Lianbo macro noise,
# non-China US export-control routing, and rescued-orphan zombie deletion.
check("is_junk_content rejects Simply Wall St 'Could Trade Below Fair Value Today'",
      nu.is_junk_content("LexinFintech Holdings (LX) Stock Could Trade Below Fair Value Today") is True)
check("Diplomacy blurb with Wang Yi title '政治局委员' is NOT China macro",
      not nu.is_macro("【中俄蒙将举行三国安全事务高级代表会晤】外交部发言人宣布：中共中央政治局委员、外交部长王毅将在北京会晤"))
check("Xinwen Lianbo TV recap is flagged by market_noise",
      nu.market_noise("【12月7日《新闻联播》主要内容】1.中共中央政治局召开会议 分析研究2027年经济工作") is True)
check("Actual Politburo economic meeting still matches China macro",
      nu.is_macro("中共中央政治局召开会议 分析研究2027年经济工作") is True)
check("Non-China US export-control quote routes to global (not China macro)",
      nu.news_tier("美国副总统万斯：将鼓励国会加强出口管制") == "global")

# Rescued unscored row rejected by AI must be deleted from `news` (no Imp=NULL zombies)
conn_z, dbp_z = make_mem_db()
try:
    now_z = datetime.now(nu.EASTERN).strftime("%Y-%m-%d %H:%M:%S")
    conn_z.execute(
        "INSERT INTO news (ticker, source, lang, item_hash, title_raw, importance, pushed, first_seen) "
        "VALUES ('MACRO','Sina724','zh','z_hash_1','【12月7日《新闻联播》主要内容】',NULL,0,?)",
        (now_z,),
    )
    conn_z.commit()
    rescued_z = nu.rescue_orphans(conn_z, {"tickers": ["LX"]})
    check("rescue_orphans picks up unscored MACRO row", len(rescued_z) == 1)
    with patch.object(nu, "_chat", return_value='[{"number":1,"relevant":false,"title_en":"Xinwen","summary":"","category":"other","importance":1,"sentiment":"neutral","push":false,"duplicate_of":null,"known_event":false,"reason":"irrel","impact":""}]'):
        nu.analyze_macro(rescued_z, {"tickers": ["LX"], "macro_translate": True},
                         {"ai_api_key": "sk-test"}, conn_z, now_z, pseudo="MACRO")
    left_z = conn_z.execute("SELECT COUNT(*) FROM news WHERE item_hash='z_hash_1'").fetchone()[0]
    check("analyze_macro deletes rescued row when AI marks relevant=false (no NULL zombie)",
          left_z == 0, f"left={left_z}")
finally:
    cleanup_db(conn_z, dbp_z)

# news_web._detect_project reads _project persisted in manifest
with tempfile.TemporaryDirectory() as td_nw:
    db_nw = os.path.join(td_nw, "news.db")
    with open(os.path.join(td_nw, "web_sync_manifest.json"), "w", encoding="utf-8") as fh:
        json.dump({"_project": "demo-fb-proj"}, fh)
    check("news_web._detect_project recovers _project from manifest",
          nw._detect_project(db_nw) == "demo-fb-proj", nw._detect_project(db_nw))

print()
print("=" * 72)
print(f"RESULT: {'ALL CHECKS PASSED' if fail == 0 else str(fail) + ' FAILURE(S)'}")
sys.exit(1 if fail else 0)
