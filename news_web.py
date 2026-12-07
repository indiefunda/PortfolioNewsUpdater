#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Export the stored news as a static, mobile-first web page.

READ-ONLY BY CONSTRUCTION. This module opens news.db with mode=ro and writes
exactly two files into the output directory. It never touches gcloud, never
writes to the database, and is deliberately separate from cloud_manager.py -
the panel is a control plane (it can run the updater, upload config and delete
rows) and must never be the thing exposed to the internet.

Usage:
    python3 news_web.py --out=DIR [--db=PATH] [--embed]

    --out=DIR    directory to write index.html + news.json into
    --db=PATH    database to read (default: news.db next to this script)
    --embed      inline the data into index.html as well, so the page also
                 works straight from file:// with no web server

The same index.html is the UI for the hosted (Firebase) version: the data
loader checks for a Firestore handle first and falls back to news.json, so
hosting it only changes the loader, not the page.
"""
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
EASTERN = ZoneInfo("America/New_York")

# ---- data ------------------------------------------------------------------

ITEM_SQL = """
SELECT id,
       COALESCE(ticker, '')                              AS ticker,
       COALESCE(source, '')                              AS source,
       COALESCE(lang, '')                                AS lang,
       COALESCE(NULLIF(title_en, ''), title_raw, '')     AS title,
       COALESCE(title_raw, '')                           AS title_raw,
       COALESCE(summary, '')                             AS summary,
       importance,
       COALESCE(sentiment, '')                           AS sentiment,
       COALESCE(category, '')                            AS category,
       COALESCE(pushed, 0)                               AS pushed,
       COALESCE(url, '')                                 AS url,
       COALESCE(published_at, '')                        AS published_at,
       COALESCE(first_seen, '')                          AS first_seen,
       COALESCE(reason, '')                              AS reason,
       COALESCE(impact, '')                              AS impact
FROM news
ORDER BY first_seen DESC, id DESC
"""


def read_items(db_path):
    """Every stored row, newest first. Opens the database read-only."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    try:
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(ITEM_SQL).fetchall()
        except sqlite3.Error as exc:
            # A fresh/partial database has no `news` table. A raw traceback here
            # was the first thing a new user saw from --sync-firebase.
            raise SystemExit(f"cannot read the news table in {db_path}: {exc}. "
                             f"Has the updater run at least once?") from exc
    finally:
        conn.close()
    return [dict(r) for r in rows]


CONFIG_NAME = "config_local.json"


def load_config(db_path=None):
    """The project config, from the DB's directory or this script's directory.

    utf-8-sig on purpose: a Windows-edited config may carry a BOM, and this
    module now reads the same file the panel/the updater do.
    """
    candidates = []
    if db_path:
        candidates.append(os.path.join(
            os.path.dirname(os.path.abspath(db_path)), CONFIG_NAME))
    candidates.append(os.path.join(BASE_DIR, CONFIG_NAME))
    for path in candidates:
        try:
            with open(path, encoding="utf-8-sig") as fh:
                cfg = json.load(fh)
        except Exception:
            continue
        if isinstance(cfg, dict):
            return cfg
    return {}


def configured_tickers(db_path=None):
    """The CURRENT portfolio, from the config file.

    The payload's ticker list used to be derived from the rows in news.db alone.
    That meant a just-added stock could not be selected in the dropdown until its
    first news arrived, while a REMOVED stock lingered for the whole 3-week
    retention - the dropdown only ever offered "old" names. The list now starts
    from the configured tickers and adds any ticker that still has stored rows
    (the page marks those as old).
    """
    cfg = load_config(db_path)
    out = []
    for t in (cfg.get("tickers") or []):
        t = str(t).strip().upper()
        if t and t not in out:
            out.append(t)
    return out


# Stored rows under these pseudo-tickers are tiers, not holdings, so they stay
# whatever the watchlist is. Kept in sync with news_updater.PSEUDO_TICKERS.
PSEUDO_TICKERS = ("MACRO", "GLOBAL")


def ticker_is_current(ticker, configured):
    """
    True when a stored row belongs to a ticker still in the watchlist.

    The hosted page mirrors the database, so a holding removed from the config
    used to keep appearing there until its rows aged out of the 21-day retention
    (HUIZ was the live case). The updater prunes those rows on its next run; this
    filter means the page and the sync are correct immediately, even before that.
    '<TICKER>~SECTOR' rows follow their base ticker.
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


def current_items(items, configured):
    """Drop rows for tickers that left the watchlist (see ticker_is_current)."""
    wanted = [t for t in (configured or []) if str(t).strip()]
    if not wanted:
        return list(items)
    return [i for i in items if ticker_is_current(i.get("ticker"), wanted)]


def allowed_emails(db_path=None):
    """Google accounts allowed to read the hosted page (lowercased).

    Published into the meta/status document; firestore.rules checks it. An
    empty list means NOBODY can read the archive - fail closed - because the
    alternative (the old `request.auth != null`) let any Google account in.
    """
    cfg = load_config(db_path)
    raw = cfg.get("web_allowed_emails") or []
    if isinstance(raw, str):
        raw = raw.replace(";", ",").split(",")
    out = []
    for e in raw:
        e = str(e).strip().lower()
        if e and "@" in e and e not in out:
            out.append(e)
    return out


def build_payload(items, configured=None):
    """The JSON the page consumes. Kept small: only fields the UI renders."""
    item_tickers = {i["ticker"] for i in items if i["ticker"]}
    configured = [t for t in (configured or []) if t]
    tickers = sorted(item_tickers | set(configured))
    return {
        "generated_at": datetime.now(EASTERN).strftime("%Y-%m-%d %H:%M:%S %Z"),
        "count": len(items),
        "pushed_count": sum(1 for i in items if i["pushed"]),
        "tickers": tickers,
        # The current config, so the page can tell a live ticker from one that
        # only still has rows (a removed holding).
        "configured_tickers": configured,
        "items": items,
    }


# ---- page ------------------------------------------------------------------
# NOTE: the JavaScript below deliberately contains NO backslash escape
# sequences outside of JSON, and never a literal newline escape inside a
# string. This HTML lives in a Python string, so a "\n" here would become a
# real newline and split the JS string (the exact bug that broke the panel).
# Every string that needs a line break in the UI builds it with join() or uses
# markup instead.

PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="dark">
<title>Portfolio news</title>
__HOSTED_HEAD__
<style>
  :root{
    --bg:#0b0d12; --card:#12151c; --border:#232733; --text:#e6e9ef;
    --muted:#8b93a7; --accent:#4f8cff; --ok:#a7f3d0; --okbg:#14532d;
    --err:#fecaca; --errbg:#7c2d12; --warn:#fde68a; --warnbg:#78350f;
  }
  *{box-sizing:border-box}
  html,body{margin:0;padding:0;background:var(--bg);color:var(--text);
    font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
    -webkit-text-size-adjust:100%}
  a{color:var(--accent)}
  header{position:sticky;top:0;z-index:5;background:rgba(11,13,18,.97);
    border-bottom:1px solid var(--border);padding:10px 12px calc(10px + env(safe-area-inset-bottom,0))}
  h1{margin:0 0 2px;font-size:16px;font-weight:600}
  .sub{color:var(--muted);font-size:12px}
  .filters{display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-top:8px}
  .filters .wide{grid-column:1 / -1}
  input,select{width:100%;background:var(--card);color:var(--text);
    border:1px solid var(--border);border-radius:8px;padding:8px;font-size:14px}
  input[type=search]{-webkit-appearance:none}
  main{padding:8px 12px 40px}
  .row{background:var(--card);border:1px solid var(--border);border-radius:10px;
    padding:10px;margin-bottom:8px;cursor:pointer}
  .row.pushed{border-left:3px solid var(--okbg)}
  .meta{display:flex;flex-wrap:wrap;gap:6px;align-items:center;
    font-size:11px;color:var(--muted);margin-bottom:5px}
  .tk{font-weight:700;color:var(--text);letter-spacing:.3px}
  .imp{background:#1d2433;border-radius:6px;padding:1px 6px;font-weight:700;color:var(--text)}
  .imp.hi{background:var(--okbg);color:var(--ok)}
  .imp.mid{background:var(--warnbg);color:var(--warn)}
  .chip{border-radius:10px;padding:1px 7px;font-weight:600}
  .pos{background:var(--okbg);color:var(--ok)}
  .neg{background:var(--errbg);color:var(--err)}
  .neu{background:#2a2e38;color:#cbd5e1}
  .title{font-size:14px;line-height:1.35}
  .body{display:none;margin-top:8px;border-top:1px solid var(--border);padding-top:8px}
  .row.open .body{display:block}
  .sum{color:#c3cad9;font-size:13px;margin:0 0 8px;white-space:pre-wrap}
  .raw{color:var(--muted);font-size:12px;margin:0 0 8px;white-space:pre-wrap}
  .links{display:flex;gap:14px;flex-wrap:wrap;font-size:13px}
  .empty{color:var(--muted);text-align:center;padding:40px 0}
  .more{display:block;width:100%;margin:10px 0 0;padding:11px;border-radius:9px;
    background:var(--card);color:var(--text);border:1px solid var(--border);font-size:14px}
  #signin{max-width:420px;margin:60px auto;padding:20px;text-align:center}
  #signin button{padding:11px 18px;border-radius:9px;border:1px solid var(--border);
    background:var(--card);color:var(--text);font-size:15px;cursor:pointer}
</style>
</head>
<body>
<header>
  <h1>Portfolio news</h1>
  <div class="sub"><span id="stats">Loading…</span><span id="auth-controls"></span></div>
  <div class="filters">
    <input class="wide" type="search" id="q" placeholder="Search title or summary…" autocomplete="off">
    <select id="ticker"><option value="">All tickers</option></select>
    <select id="status">
      <option value="">Pushed + stored</option>
      <option value="pushed">Pushed only</option>
      <option value="stored">Stored only</option>
    </select>
    <select id="minImp">
      <option value="0">Any importance</option>
      <option value="4">4+</option>
      <option value="6">6+</option>
      <option value="8">8+</option>
    </select>
    <select id="sentiment">
      <option value="">Any sentiment</option>
      <option value="positive">positive</option>
      <option value="negative">negative</option>
      <option value="neutral">neutral</option>
    </select>
    <select class="wide" id="sort">
      <option value="newest">Newest first</option>
      <option value="oldest">Oldest first</option>
      <option value="importance">Most important first</option>
    </select>
  </div>
</header>
<main>
  <div id="list"></div>
  <button class="more" id="more" style="display:none">Show more</button>
</main>
<script>
// ---- data loader -----------------------------------------------------------
// Two sources, one page. The hosted build sets window.__GL_FIRESTORE__ to a
// query function; the static export fetches news.json (or uses the copy
// embedded below). Everything after this block is source-agnostic.
var EMBEDDED = __EMBEDDED_DATA__;

async function loadData(){
  if (typeof window.__GL_FIRESTORE__ === 'function') {
    return await window.__GL_FIRESTORE__();
  }
  if (EMBEDDED) { return EMBEDDED; }
  var r = await fetch('news.json', {cache:'no-store'});
  return await r.json();
}

// ---- state -----------------------------------------------------------------
var ALL = [], VIEW = [], SHOWN = 0, PAGE = 150;
var F = {q:'', ticker:'', status:'', minImp:0, sentiment:'', sort:'newest'};

function esc(s){
  return String(s == null ? '' : s).replace(/[&<>"']/g, function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];
  });
}

// Escaping does not make a URL safe: `javascript:` and `data:` contain no
// HTML-special character, so they survived esc() and rendered as clickable
// "Original" links. Only http(s) may become an anchor.
function safeHref(u){
  u = String(u == null ? '' : u).trim();
  return /^https?:\/\//i.test(u) ? u : '';
}

// URL params and saved filters can name a ticker that no longer exists, or a
// value the <select> has no option for. The old page then filtered everything
// out and showed "Nothing matches these filters." with no visible cause.
function sanitizeFilters(){
  function has(selectId, value){
    var el = document.getElementById(selectId);
    if (!el) return true;
    return Array.prototype.some.call(el.options, function(o){ return o.value === value; });
  }
  if (!has('ticker', F.ticker)) F.ticker = '';
  if (!has('status', F.status)) F.status = '';
  if (!has('sentiment', F.sentiment)) F.sentiment = '';
  if (!has('sort', F.sort)) F.sort = 'newest';
  var imp = document.getElementById('minImp');
  if (imp && !Array.prototype.some.call(imp.options, function(o){
        return (parseInt(o.value, 10) || 0) === (parseInt(F.minImp, 10) || 0); })){
    F.minImp = 0;
  }
}

function fmtDate(s){
  // "2026-09-11 17:00:58" -> "09-11 17:00" (no timezone maths; already ET)
  if (!s || s.length < 16) return s || '';
  return s.slice(5, 10) + ' ' + s.slice(11, 16);
}

function impClass(n){
  if (n == null) return '';
  if (n >= 8) return 'hi';
  if (n >= 5) return 'mid';
  return '';
}

function sentClass(s){
  s = String(s || '').toLowerCase();
  if (s === 'positive' || s === 'bullish') return 'pos';
  if (s === 'negative' || s === 'bearish') return 'neg';
  return 'neu';
}

function match(it){
  if (F.ticker && it.ticker !== F.ticker) return false;
  if (F.status === 'pushed' && !it.pushed) return false;
  if (F.status === 'stored' && it.pushed) return false;
  if (F.sentiment && String(it.sentiment || '').toLowerCase() !== F.sentiment) return false;
  if (F.minImp > 0 && (it.importance == null || it.importance < F.minImp)) return false;
  if (F.q){
    var hay = ((it.title || '') + ' ' + (it.title_raw || '') + ' ' +
               (it.summary || '')).toLowerCase();
    if (hay.indexOf(String(F.q).toLowerCase()) === -1) return false;
  }
  return true;
}

function applyFilters(){
  VIEW = ALL.filter(match);
  if (F.sort === 'oldest') VIEW.reverse();
  else if (F.sort === 'importance'){
    VIEW.sort(function(a,b){
      var d = (b.importance == null ? -1 : b.importance) - (a.importance == null ? -1 : a.importance);
      return d !== 0 ? d : String(b.first_seen).localeCompare(String(a.first_seen));
    });
  }
  SHOWN = 0;
  document.getElementById('list').innerHTML = '';
  renderMore();
  updateStats();
}

function updateStats(){
  var el = document.getElementById('stats');
  var pushed = VIEW.filter(function(i){ return i.pushed; }).length;
  el.textContent = VIEW.length + ' of ' + ALL.length + ' items · ' + pushed +
    ' pushed · updated ' + (META.generated_at || '');
}

function rowHtml(it){
  var links = [];
  var url = safeHref(it.url);
  if (url) links.push('<a href="' + esc(url) + '" target="_blank" rel="noopener">Original</a>');
  if (url && it.lang === 'zh')
    links.push('<a href="https://translate.google.com/translate?sl=auto&amp;tl=en&amp;u=' +
      encodeURIComponent(url) + '" target="_blank" rel="noopener">Translate</a>');
  var body = [];
  if (it.summary) body.push('<p class="sum">' + esc(it.summary) + '</p>');
  if (it.title_raw && it.title_raw !== it.title)
    body.push('<p class="raw">' + esc(it.title_raw) + '</p>');
  if (it.reason) body.push('<p class="raw">Why: ' + esc(it.reason) + '</p>');
  if (links.length) body.push('<div class="links">' + links.join('') + '</div>');

  return '<div class="row' + (it.pushed ? ' pushed' : '') + '" data-i="' + it.id + '">' +
    '<div class="meta">' +
      '<span class="tk">' + esc(it.ticker) + '</span>' +
      (it.importance != null ? '<span class="imp ' + impClass(it.importance) + '">' + esc(it.importance) + '</span>' : '') +
      (it.sentiment ? '<span class="chip ' + sentClass(it.sentiment) + '">' + esc(it.sentiment) + '</span>' : '') +
      '<span>' + esc(fmtDate(it.first_seen)) + '</span>' +
      '<span>' + esc(it.source) + '</span>' +
      (it.pushed ? '<span class="chip pos">pushed</span>' : '') +
    '</div>' +
    '<div class="title">' + esc(it.title) + '</div>' +
    (body.length ? '<div class="body">' + body.join('') + '</div>' : '') +
  '</div>';
}

function renderMore(){
  var slice = VIEW.slice(SHOWN, SHOWN + PAGE);
  if (!slice.length){
    if (SHOWN === 0)
      document.getElementById('list').innerHTML = '<div class="empty">' +
        (ALL.length ? 'Nothing matches these filters.' : 'The archive is empty.') +
        '</div>';
    document.getElementById('more').style.display = 'none';
    return;
  }
  document.getElementById('list').insertAdjacentHTML('beforeend', slice.map(rowHtml).join(''));
  SHOWN += slice.length;
  document.getElementById('more').style.display = SHOWN < VIEW.length ? 'block' : 'none';
  document.getElementById('more').textContent = 'Show more (' + (VIEW.length - SHOWN) + ' left)';
}

function saveFilters(){
  try { localStorage.setItem('gl_filters', JSON.stringify(F)); } catch(e){}
}

// Filters can also come from the URL, so a link (for example from a Telegram
// digest) lands on a useful view instead of the unfiltered list. Applied AFTER
// the saved filters so the link wins.
function applyUrlParams(){
  try {
    var p = new URLSearchParams(window.location.search);
    if (p.get('ticker'))    F.ticker = String(p.get('ticker')).toUpperCase();
    if (p.get('q'))         F.q = p.get('q');
    if (p.get('minImp'))    F.minImp = parseInt(p.get('minImp'), 10) || 0;
    if (p.get('sentiment')) F.sentiment = String(p.get('sentiment')).toLowerCase();
    if (p.get('status'))    F.status = p.get('status');
    if (p.get('sort'))      F.sort = p.get('sort');
  } catch(e){ /* no URLSearchParams: keep the stored filters */ }
}

function loadFilters(){
  try {
    var raw = localStorage.getItem('gl_filters');
    if (!raw) return;
    var s = JSON.parse(raw);
    Object.keys(F).forEach(function(k){ if (s[k] !== undefined) F[k] = s[k]; });
  } catch(e){}
}

var META = {generated_at:''};
var WIRED = false;

// Single entry point for data, whichever source it came from. The hosted build
// sets window.__GL_HOSTED__ and calls this from its auth module once the user
// is signed in; the static build calls it from boot() below.
window.__glSetData = function(data){
  ALL = (data && data.items) || [];
  META.generated_at = (data && data.generated_at) || '';

  var sel = document.getElementById('ticker');
  while (sel.options.length > 1) sel.remove(1);
  var have = {'': 1};
  var tickers = (data && data.tickers) || [];
  var configured = (data && data.configured_tickers) || [];
  if (!tickers.length){
    tickers = ALL.map(function(i){ return i.ticker; })
      .filter(function(t, idx, arr){ return t && arr.indexOf(t) === idx; })
      .sort();
  }
  // "Old" means ONE thing: a holding that left the watchlist. MACRO and GLOBAL
  // are TIERS - they exist whatever the portfolio is - and '<TICKER>~SECTOR'
  // rows belong to their base ticker. Labelling the China-macro section "(old)"
  // because it is not a stock made no sense.
  function isTierTicker(t){
    var base = String(t || '').split('~')[0];
    return base === 'MACRO' || base === 'GLOBAL';
  }
  function isOldHolding(t){
    if (!configured.length || isTierTicker(t)) return false;
    return configured.indexOf(String(t || '').split('~')[0]) === -1;
  }
  tickers.forEach(function(t){
    if (have[t]) return;
    have[t] = 1;
    var o = document.createElement('option');
    o.value = t;
    o.textContent = isOldHolding(t) ? (t + ' (old)') : t;
    sel.appendChild(o);
  });

  if (!WIRED){ loadFilters(); applyUrlParams(); }
  sanitizeFilters();
  if (!WIRED){ wire(); WIRED = true; }
  else { syncFilterControls(); }
  applyFilters();
};

function syncFilterControls(){
  ['q','ticker','status','minImp','sentiment','sort'].forEach(function(id){
    var el = document.getElementById(id);
    if (el) el.value = String(F[id]);
  });
}

function wire(){
  var ids = ['q','ticker','status','minImp','sentiment','sort'];
  ids.forEach(function(id){
    var el = document.getElementById(id);
    el.value = String(F[id]);
    var ev = (id === 'q') ? 'input' : 'change';
    el.addEventListener(ev, function(){
      F[id] = (id === 'minImp') ? parseInt(el.value,10) || 0 : el.value;
      saveFilters();
      clearTimeout(window.__t);
      window.__t = setTimeout(applyFilters, id === 'q' ? 120 : 0);
    });
  });
  document.getElementById('more').addEventListener('click', renderMore);
  document.getElementById('list').addEventListener('click', function(ev){
    var row = ev.target.closest('.row');
    if (row && !ev.target.closest('a')) row.classList.toggle('open');
  });
}

async function boot(){
  // The hosted build loads data through its own auth module instead.
  if (window.__GL_HOSTED__) return;
  var data;
  try {
    data = await loadData();
  } catch(e){
    document.getElementById('stats').textContent = 'Could not load data: ' + e.message;
    return;
  }
  window.__glSetData(data);
}

boot();
</script>
</body>
</html>
"""


def build_index(payload, embed, hosted_head=""):
    """The page HTML.

    `embed` inlines the data so file:// works with no server. `hosted_head`
    injects the Firebase bootstrap for the hosted build; when it is empty the
    page is a plain static file.
    """
    if embed:
        # Escape '<' so a title containing "</script>" cannot close the tag.
        blob = json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c")
    else:
        blob = "null"
    return PAGE.replace("__EMBEDDED_DATA__", blob).replace("__HOSTED_HEAD__", hosted_head)


HOSTED_HEAD = """<script>
  // Set BEFORE the page script runs: the hosted build gets its data from the
  // auth module below, not from news.json.
  window.__GL_HOSTED__ = true;
  window.__GL_FIREBASE_CONFIG__ = __FIREBASE_CONFIG__;
  // Watchdog for a module that never executes: a blocked CDN, an offline
  // device or a 404 on firebase-boot.js used to leave the page saying
  // "Loading…" forever with no error anywhere.
  window.__GL_BOOTED__ = false;
  setTimeout(function(){
    if (window.__GL_BOOTED__) return;
    var s = document.getElementById('stats');
    var l = document.getElementById('list');
    if (s && /Loading/.test(s.textContent))
      s.textContent = 'Could not start the reader - the sign-in module did not load.';
    if (l && !l.innerHTML)
      l.innerHTML = '<div class="empty">The authentication module could not load. '
        + 'This is usually a blocked CDN, an ad-blocker, or an offline device. '
        + 'Reload once the connection is back.</div>';
  }, 12000);
</script>
<script type="module" src="firebase-boot.js"></script>"""

# The keys the Firebase SDK cannot start without. Checked up front because a
# wrong paste (the admin SDK's service-account JSON, or a config missing appId)
# otherwise produces a blank page with no useful error in the browser.
FIREBASE_REQUIRED = ("apiKey", "authDomain", "projectId", "appId")


def validate_firebase_config(cfg):
    """Raise a readable error rather than shipping a page that cannot boot."""
    if not isinstance(cfg, dict):
        raise SystemExit("firebase config must be a JSON object")
    if "type" in cfg and "private_key" in cfg:
        raise SystemExit(
            "that looks like a SERVICE ACCOUNT key, not a web app config.\n"
            "  Download it from: Project settings -> Your apps -> Web app -> "
            "SDK setup and configuration -> Config.\n"
            "  A service-account key must never be placed in a web page.")
    missing = [k for k in FIREBASE_REQUIRED if not cfg.get(k)]
    if missing:
        raise SystemExit(
            f"firebase config is missing {', '.join(missing)}.\n"
            "  Copy the whole `firebaseConfig` object from Project settings -> "
            "Your apps -> Web.")
    return cfg


def export(db_path, out_dir, embed=False, hosted=False, firebase_config=None):
    """Write the site. Returns (path, count).

    hosted=True emits the Firestore-backed page and copies firebase-boot.js
    instead of writing news.json - the data lives in Firestore behind auth.
    """
    if hosted and embed:
        raise SystemExit("cannot combine --hosted and --embed (would inline private data into public HTML)")
    if hosted:
        if not firebase_config:
            raise SystemExit("--hosted needs --firebase-config=PATH (the JSON "
                             "Firebase console gives you for a web app)")
        items = []
        payload = build_payload([], [])
    else:
        if not os.path.exists(db_path):
            raise SystemExit(f"database not found: {db_path}")
        items = read_items(db_path)
        configured = configured_tickers(db_path)
        items = current_items(items, configured)
        payload = build_payload(items, configured)
    os.makedirs(out_dir, exist_ok=True)

    head = ""
    if hosted:
        head = HOSTED_HEAD.replace(
            "__FIREBASE_CONFIG__",
            json.dumps(validate_firebase_config(firebase_config), ensure_ascii=False))
        src = os.path.join(BASE_DIR, "web", "firebase-boot.js")
        with open(src, encoding="utf-8") as fh:
            boot = fh.read()
        with open(os.path.join(out_dir, "firebase-boot.js"), "w",
                  encoding="utf-8") as fh:
            fh.write(boot)
    else:
        with open(os.path.join(out_dir, "news.json"), "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))

    with open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(build_index(payload, embed, hosted_head=head))
    return os.path.join(out_dir, "index.html"), len(items)


def payload_tickers(db_path):
    """Small summary line: how many tickers are represented."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    try:
        n = conn.execute("SELECT COUNT(DISTINCT ticker) FROM news").fetchone()[0]
    finally:
        conn.close()
    return f"{n} ticker(s)"


# ---------------------------------------------------------------------------
# Firestore sync
# ---------------------------------------------------------------------------
# Pushes the stored rows to Firestore so the hosted page can read them behind a
# Google sign-in. Firestore rather than a public JSON file is the whole point:
# an auth-gated page over an unprotected JSON file hides only the UI, not the
# data - anyone with the URL could still fetch the archive.
#
# Uses the Firestore REST API with a token from the GCE metadata server, so it
# needs NO key file on the VM and NO new Python dependency (this project only
# uses `requests`). A local manifest means a sync costs ZERO Firestore reads:
# only rows whose content changed are written, and only vanished ids deleted.
FS_BASE = ("https://firestore.googleapis.com/v1/projects/{project}"
           "/databases/(default)/documents")
FS_COMMIT_LIMIT = 500        # Firestore's cap per commit call
MANIFEST_NAME = "web_sync_manifest.json"


def _fs_token():
    """Access token for the VM's own service account, from the metadata server."""
    import requests
    resp = requests.get(
        "http://metadata.google.internal/computeMetadata/v1/instance/"
        "service-accounts/default/token",
        headers={"Metadata-Flavor": "Google"}, timeout=10)
    resp.raise_for_status()
    return resp.json()["access_token"]


def _fs_value(v):
    """Firestore REST is explicitly typed - a bare int is rejected."""
    if v is None:
        return {"nullValue": None}
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, (list, tuple)):
        return {"arrayValue": {"values": [_fs_value(x) for x in v]}}
    return {"stringValue": str(v)}


def _fs_fields(item):
    keys = ("ticker", "source", "lang", "title", "title_raw", "summary",
            "importance", "sentiment", "category", "pushed", "url",
            "published_at", "first_seen", "reason", "impact")
    return {k: _fs_value(item.get(k)) for k in keys}


def _row_fingerprint(item):
    import hashlib
    blob = json.dumps(item, sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def _manifest_path(db_path):
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), MANIFEST_NAME)


def _fs_list_news_ids(project, token):
    """Every document id currently in the `news` collection.

    Only used by --reconcile, which is the answer to a missing/rotated
    manifest: without it, deletions are derived from the previous manifest
    alone, so rows purged from news.db stayed on the hosted page forever.
    """
    import requests
    ids, page = [], None
    url = FS_BASE.format(project=project) + "/news"
    while True:
        params = {"pageSize": 300, "mask.fieldPaths": "ticker"}
        if page:
            params["pageToken"] = page
        resp = requests.get(url, params=params, timeout=60,
                            headers={"Authorization": f"Bearer {token}"})
        if resp.status_code == 404:
            return ids
        if resp.status_code >= 300:
            raise SystemExit(f"  [firebase] list failed {resp.status_code}: "
                             f"{resp.text[:300]}")
        data = resp.json() or {}
        for doc in (data.get("documents") or []):
            name = str(doc.get("name") or "")
            if name:
                ids.append(name.rstrip("/").rsplit("/", 1)[-1])
        page = data.get("nextPageToken")
        if not page:
            return ids


def sync_firestore(db_path, project, dry_run=False, reconcile=False):
    """Mirror news.db into Firestore. Returns (written, deleted, unchanged)."""
    # Rows for holdings that left the watchlist are dropped here as well as in
    # the URL-level filter: the sync must DELETE their documents from Firestore,
    # which it derives from "ids that vanished from the payload".
    items = current_items(read_items(db_path), configured_tickers(db_path))
    manifest_file = _manifest_path(db_path)
    try:
        with open(manifest_file, encoding="utf-8-sig") as fh:
            previous = json.load(fh)
        if not isinstance(previous, dict):
            previous = {}
    except Exception as exc:
        previous = {}
        print(f"  [firebase] WARNING: no readable sync manifest ({exc}). "
              f"Deletions cannot be derived from it; run with --reconcile to "
              f"remove documents that are no longer in the database.")

    wanted, writes, unchanged = {}, [], 0
    for it in items:
        key = str(it["id"])
        fp = _row_fingerprint(it)
        wanted[key] = fp
        if previous.get(key) == fp:
            unchanged += 1
            continue
        writes.append({"update": {
            "name": f"projects/{project}/databases/(default)/documents/news/{key}",
            "fields": _fs_fields(it)}})
    # Keys starting with "_" are manifest bookkeeping, not row ids.
    delete_ids = {k for k in previous
                  if not str(k).startswith("_") and k not in wanted}
    deletes = [{"delete": f"projects/{project}/databases/(default)/documents/news/{k}"}
               for k in sorted(delete_ids)]

    # One tiny meta doc so the page can tell whether its cache is stale with a
    # single read instead of re-fetching every row on every visit. It also
    # carries the CONFIGURED tickers (the dropdown must offer a stock the user
    # just added) and the ACCESS ALLOWLIST enforced by firestore.rules.
    allowed = allowed_emails(db_path)
    rows_hash = hashlib.sha1(
        "|".join(f"{k}:{wanted[k]}" for k in sorted(wanted)).encode("utf-8")
    ).hexdigest() if wanted else hashlib.sha1(b"").hexdigest()
    meta_core = {
        "count": len(items),
        "pushed_count": sum(1 for i in items if i["pushed"]),
        "tickers": configured_tickers(db_path),
        "allowed_emails": allowed,
        "rows_hash": rows_hash,
    }
    prev_meta = previous.get("_meta") if isinstance(previous.get("_meta"), dict) else {}
    # generated_at must only move when something actually changed: the page
    # compares it to decide whether to re-read the whole collection, and
    # rewriting it on every sync forced every device to re-read twice a day.
    meta_changed = {k: prev_meta.get(k) for k in meta_core} != meta_core
    meta = dict(meta_core)
    meta["generated_at"] = (
        prev_meta.get("generated_at")
        or datetime.now(EASTERN).strftime("%Y-%m-%d %H:%M:%S %Z")
    ) if not meta_changed else datetime.now(EASTERN).strftime("%Y-%m-%d %H:%M:%S %Z")
    if meta_changed:
        writes.append({"update": {
            "name": f"projects/{project}/databases/(default)/documents/meta/status",
            "fields": {k: _fs_value(v) for k, v in meta.items()}}})
    else:
        print("  [firebase] meta unchanged (cache invalidation stays quiet).")
    if not allowed:
        print("  [firebase] WARNING: web_allowed_emails is empty. With the "
              "current firestore.rules NOBODY can read the hosted page. Add your "
              "Google email in the panel's Configuration tab.")

    print(f"  [firebase] {len(items)} row(s): "
          f"{len([w for w in writes if 'meta/status' not in w['update']['name']])} "
          f"row(s) to write, {len(deletes)} to delete, {unchanged} unchanged")
    if dry_run:
        if reconcile:
            print("  [firebase] --dry-run: reconcile needs a real run (it must "
                  "list the collection); nothing sent.")
        print("  [firebase] --dry-run: nothing sent.")
        return len(writes), len(deletes), unchanged

    if not writes and not deletes and not reconcile:
        print("  [firebase] already in sync.")
        return 0, 0, unchanged
    import requests
    token = _fs_token()
    if reconcile:
        existing = set(_fs_list_news_ids(project, token))
        # Exclude IDs already queued for deletion from the manifest diff:
        # Firestore :commit rejects duplicate operations on the same document.
        orphans = sorted(existing - set(wanted) - delete_ids)
        if orphans:
            print(f"  [firebase] reconcile: {len(orphans)} document(s) no longer "
                  f"in news.db -> delete")
            deletes.extend({"delete": f"projects/{project}/databases/(default)/"
                                      f"documents/news/{k}"} for k in orphans)
            if not meta_changed:
                meta["generated_at"] = datetime.now(EASTERN).strftime("%Y-%m-%d %H:%M:%S %Z")
                writes.append({"update": {
                    "name": f"projects/{project}/databases/(default)/documents/meta/status",
                    "fields": {k: _fs_value(v) for k, v in meta.items()}}})
        else:
            print("  [firebase] reconcile: no orphaned documents.")
    if not writes and not deletes:
        print("  [firebase] already in sync.")
        return 0, 0, unchanged
    url = FS_BASE.format(project=project) + ":commit"
    ops = writes + deletes
    sent = 0
    for start in range(0, len(ops), FS_COMMIT_LIMIT):
        chunk = ops[start:start + FS_COMMIT_LIMIT]
        resp = requests.post(url, timeout=120,
                             headers={"Authorization": f"Bearer {token}",
                                      "Content-Type": "application/json"},
                             json={"writes": chunk})
        if resp.status_code >= 300:
            raise SystemExit(f"  [firebase] commit failed {resp.status_code}: "
                             f"{resp.text[:400]}")
        sent += len(chunk)
        print(f"  [firebase] committed {sent}/{len(ops)} operation(s)")

    # Record the manifest only after Firestore accepted everything, so a failed
    # run retries next time instead of silently skipping those rows forever.
    manifest = dict(wanted)
    manifest["_meta"] = meta
    manifest["_project"] = project
    with open(manifest_file, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh)
    print(f"  [firebase] synced. manifest -> {manifest_file}")
    return len(writes), len(deletes), unchanged


def _detect_project(db_path):
    """Best-effort GCP/Firebase project ID discovery for --sync-firebase.

    Order: config_local.json['firebase_project'] -> previous manifest['_project']
    -> .firebaserc default project -> GCE VM metadata server project-id.
    """
    cfg = load_config(db_path)
    proj = str(cfg.get("firebase_project") or "").strip()
    if proj:
        return proj
    manifest_file = _manifest_path(db_path)
    try:
        with open(manifest_file, encoding="utf-8-sig") as fh:
            prev = json.load(fh)
        if isinstance(prev, dict):
            proj = str(prev.get("_project") or "").strip()
            if proj:
                return proj
    except Exception:
        pass
    for rc_dir in (os.path.dirname(os.path.abspath(db_path)), BASE_DIR):
        rc_path = os.path.join(rc_dir, ".firebaserc")
        try:
            with open(rc_path, encoding="utf-8-sig") as fh:
                rc = json.load(fh)
            proj = str(((rc or {}).get("projects") or {}).get("default") or "").strip()
            if proj:
                return proj
        except Exception:
            pass
    try:
        import requests
        resp = requests.get(
            "http://metadata.google.internal/computeMetadata/v1/project/project-id",
            headers={"Metadata-Flavor": "Google"}, timeout=3)
        if resp.status_code == 200 and resp.text.strip():
            return resp.text.strip()
    except Exception:
        pass
    return ""


def main():
    out_dir = None
    db_path = os.path.join(BASE_DIR, "news.db")
    embed = "--embed" in sys.argv
    project = None
    for a in sys.argv:
        if a.startswith("--out="):
            out_dir = a.split("=", 1)[1].strip()
        elif a.startswith("--db="):
            db_path = a.split("=", 1)[1].strip()
        elif a.startswith("--project="):
            project = a.split("=", 1)[1].strip()

    if "--sync-firebase" in sys.argv:
        if not project or project.lower() == "auto":
            project = _detect_project(db_path)
        if not project:
            print("Usage: python3 news_web.py --sync-firebase --project=PROJECT "
                  "[--db=PATH] [--dry-run] [--reconcile]")
            sys.exit(2)
        sync_firestore(db_path, project, dry_run="--dry-run" in sys.argv,
                       reconcile="--reconcile" in sys.argv)
        return

    if not out_dir:
        print("Usage: python3 news_web.py --out=DIR [--db=PATH] [--embed]")
        print("       python3 news_web.py --out=DIR --hosted --firebase-config=FILE")
        print("       python3 news_web.py --sync-firebase --project=PROJECT [--dry-run] [--reconcile]")
        sys.exit(2)
    firebase_config = None
    for a in sys.argv:
        if a.startswith("--firebase-config="):
            with open(a.split("=", 1)[1].strip(), encoding="utf-8") as fh:
                firebase_config = json.load(fh)
    hosted = "--hosted" in sys.argv
    path, count = export(db_path, out_dir, embed=embed,
                         hosted=hosted,
                         firebase_config=firebase_config)
    if hosted:
        print(f"  [web] hosted build -> {path} (+ firebase-boot.js, no news.json)")
    else:
        size = os.path.getsize(os.path.join(out_dir, "news.json"))
        print(f"  [web] exported {count} item(s) -> {path} "
              f"(+ news.json, {size // 1024} KB)")
    if not hosted or os.path.exists(db_path):
        print(f"  [web] archive: {payload_tickers(db_path)}")


if __name__ == "__main__":
    main()
