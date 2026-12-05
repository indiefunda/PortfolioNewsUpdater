#!/usr/bin/env python3
"""
PortfolioNewsUpdater - local Windows control panel.

Serves an HTML dashboard that manages the news updater on your Google Cloud
VM. It wraps the official `gcloud` CLI so you never type SSH commands.
Authentication uses Google's own OAuth login (opens in your browser).

Run it with:   python cloud_manager.py
Then open:     http://localhost:8001

This can share the same free VM as the price monitor - it just deploys the
news files and adds a separate 2x-daily cron job.
"""

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.request
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "config_local.json")
SECRETS_FILE = os.path.join(BASE_DIR, "secrets_local.json")
PORT = 8001
# Written at startup with the URL the panel actually bound to, so the launcher
# opens THIS panel rather than whatever else is listening on the default port.
PANEL_URL_FILE = "panel_url.txt"
# The hosted news page's address, as its own one-line file: the link is easy to
# lose inside the ~40-key config, and this is what open_web.cmd reads.
WEB_URL_FILE = "web_url.txt"

# VM defaults (reuse the same free VM as the price monitor)
VM_NAME = "stock-monitor"
VM_MACHINE = "e2-micro"
VM_IMAGE = "debian-12"
VM_ZONES = [
    "us-east1-b", "us-east1-c", "us-east1-d",
    "us-central1-a", "us-central1-b", "us-central1-c",
    "us-west1-a", "us-west1-b",
    "us-east4-a", "us-east4-b",
]

DEFAULT_CONFIG = {
    "tickers": [],
    "enabled": True,
    "initial_lookback_hours": 24,
    "max_items_per_run": 40,
    "max_digest_items": 10,
    "ai_provider": "deepseek",
    "ai_model": "deepseek-v4-flash",
    "ai_base_url": "https://api.deepseek.com",
    # Rolling retention: ~3 weeks of news AND dedup hashes (so recycled news
    # re-surfaces after the window; dedup still stops re-push inside it).
    "news_retention_days": 21,
    "seen_retention_days": 21,
    # "all" pushes the top-N by importance; "score" only pushes >= push_min_score.
    # Either way: nothing below push_min_importance (floor) is pushed, the AI's
    # per-item push veto is honored, and seats are handed out round-robin per
    # ticker (max push_max_per_ticker each) so one busy name can't fill the
    # digest while another name with real news gets nothing.
    "push_mode": "all",
    "push_min_score": 7,
    "push_min_importance": 5,
    "push_max_per_ticker": 2,
    # Quiet-run heartbeat: a run that delivers nothing is indistinguishable from
    # a run that never happened, so after this many consecutive silent scheduled
    # runs a short "still alive, just quiet" line goes to Telegram. 0 disables.
    # `heartbeat_reminder_every` spaces the reminders during a long quiet stretch.
    # No panel input (hand-edit config_local.json); see GUIDE-NEWS.md.
    "heartbeat_after_quiet_runs": 2,
    "heartbeat_reminder_every": 4,
    # The read-only web view of the archive (see SETUP-WEB.md). When set, the
    # digest's "N more stored, not pushed" line links here instead of dead-ending,
    # and it is the URL you open on your phone. Empty = no link, plain count.
    "web_url": "",
    # Google accounts allowed to read the hosted archive. Enforced by
    # firestore.rules through the meta/status document that --sync-firebase
    # writes; empty means NOBODY can read it (fail closed).
    "web_allowed_emails": [],
    # Nothing published longer ago than this is ever pushed (stored only), no
    # matter how the AI scored it - this is the "I already read this days ago"
    # guard for recycled coverage. Regulatory items are exempt. 0 disables.
    "push_max_age_hours": 72,
    # Event-level guard: a corporate event (an earnings release for a given
    # fiscal period, an EGM, a dividend) is pushed ONCE. Every later article
    # about that same event - another outlet, a translated headline - is
    # suppressed for this many days. 0 disables.
    "event_repeat_window_days": 7,
    # Optional extra sections (both OFF by default).
    #   sector_watch   - industry news that never mentions the company, shown
    #                    in its own 🏭 SECTOR CONTEXT section instead of being
    #                    mixed into the per-stock items.
    #   global_markets - systemic US/global items (Fed, CPI, payrolls) in their
    #                    own 🌍 GLOBAL MARKETS section, kept apart from
    #                    CHINA MACRO. A daily index recap is scored low and
    #                    dropped.
    "sector_watch": False,
    "sector_watch_max_per_run": 2,
    "global_markets": False,
    "global_markets_max_per_run": 2,
    # Tavily free plan = 1,000 credits/month; 1 basic search = 1 credit.
    # Daily cap 30 (~900/month worst case) + monthly hard cap 900, and a
    # ticker is skipped when free sources already covered it that run.
    "tavily_max_daily_searches": 30,
    "tavily_max_monthly_searches": 900,
    "tavily_min_free_items": 4,
    # Company lookup: re-run auto-discovery for a ticker after this many days
    # (monthly default - new subsidiaries found are alerted on Telegram).
    "lookup_refresh_days": 30,
    # China macro watch: huge policy/market news (rate cuts, stimulus,
    # assisted-loan regulation) gated FREE by regex; only matched items reach
    # the AI (one tiny batched call per run), pushed in their own digest
    # section, capped at macro_max_per_run. macro_translate=false = zero AI.
    "macro_enabled": True,
    "macro_max_per_run": 3,
    "macro_translate": True,
    "macro_keywords": [],
    # EXA neural search: semantic recall for big/impact news + subsidiary
    # discovery (free plan ~1,000/month, hard-budgeted like Tavily).
    "exa_max_daily_searches": 32,
    "exa_max_monthly_searches": 980,
    "exa_min_free_items": 6,
    # DeepSeek Search/Fetch: in-house search engine, $0.75 per 1,000 SUCCESSFUL
    # requests (empty results are free). Counts billable calls only. It is the
    # cheap parallel/backup source, especially for Chinese coverage.
    "deepseek_max_daily_searches": 100,
    "deepseek_max_monthly_searches": 2000,
    "sources": {
        "sec": True,
        "hkex": True,  # Official HKEX filings (prefix.do -> stockId -> titleSearchServlet)
        "yahoo_finance": True,  # Yahoo Finance per-ticker RSS (PR wires, earnings, Nasdaq notices)
        "seeking_alpha": True,  # Seeking Alpha per-ticker RSS (flashes, earnings, transcripts)
        "substack": True,  # Substack search + configured portfolio substack_feeds RSS
        "google_news_zh": True,
        "google_news_site": True,  # official company websites (site: search)
        "google_news_macro": True,  # macro query (rate cuts / loan regulation)
        "eastmoney": True,
        "guba": True,  # Eastmoney 股吧 per-stock Chinese board
        "eastmoney_724": True,  # Eastmoney 7x24 fast-news wire (real-time tape)
        "sina_724": True,  # Sina 7x24 fast-news wire
        "exa": True,  # EXA neural per-ticker impact search
        "exa_macro": True,  # EXA neural macro search (semantic, no regex)
        "deepseek_search": True,  # DeepSeek Search per ticker (cheap; Chinese index)
        "deepseek_macro": True,  # DeepSeek Search for the macro tier
        "deepseek_corp": True,  # corporate actions, rolling 21-day window
        "deepseek_hk": True,  # HK listing code / filings, rolling 21-day window
        "deepseek_press": True,  # one rotating financial-paper site per day
        "regulators": True,  # NFRA/CSRC/PBoC penalty announcements (macro tier)
        "sector_regulation": True,  # industry rules searched by THEME, no company name
        "baidu": False,  # captcha-blocked from server IPs - off by default
        "tavily": True,
        "google_news_en": True,
    },
    # Candidates the AI judges for relevance per run. This used to sit INSIDE
    # the `sources` dict, where the updater never looked for it.
    "macro_triage_pool_max": 60,
    # Per-ticker Chinese identity: the key to finding real Chinese news.
    #   name_zh         -> company's Chinese name (e.g. 乐信)
    #   name_en         -> English name (for the AI prompt)
    #   aliases_zh      -> other names the company goes by
    #   subsidiaries_zh -> brands/subsidiaries (e.g. 分期乐, 桔子理财)
    "ticker_meta": {},
    "rss_feeds": {},
    "substack_feeds": [],
}
DEFAULT_SECRETS = {
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "ai_api_key": "",
    "tavily_api_key": "",
    "exa_api_key": "",
    # Optional: only needed when the AI provider is NOT DeepSeek but you still
    # want the DeepSeek Search source.
    "deepseek_api_key": "",
}
# The secret fields the panel round-trips. Placeholder sent to the browser
# instead of the real value; if an upload echoes it back, the stored key is kept.
SECRET_KEYS = tuple(DEFAULT_SECRETS.keys())
SECRET_MASK = "__KEEP__"

# Endpoints that CHANGE something or trigger remote actions. All are POST-only
# with JSON Content-Type and Origin checks so a foreign page cannot trigger them
# via <img src="..."> or a cross-site HTML form.
POST_ONLY_API = (
    "/api/upload", "/api/delete_news", "/api/auth_code",
    "/api/auth", "/api/create_vm", "/api/run_now", "/api/purge_junk",
    "/api/purge_duplicates", "/api/regroup_events", "/api/rediscover",
    "/api/adhoc_scan", "/api/translate", "/api/translate_stored",
)
MUTATING_API = POST_ONLY_API


_READ_ERRORS = {}
_READ_ERR_LOCK = threading.Lock()


def _read_json(path, default):
    """
    Read one JSON file, tolerating a UTF-8 BOM and NEVER failing silently.

    A BOM (PowerShell 5.1 / VS Code "UTF-8 with BOM" / older Notepad) made
    json.load raise; the old code returned the default, so a valid config looked
    EMPTY in the panel - every ticker, name and secret blank - and the next
    Upload wrote that emptiness back. The error is recorded so /api/config can
    show it and the UI can disable Upload.
    """
    if not os.path.exists(path):
        with _READ_ERR_LOCK:
            _READ_ERRORS.pop(path, None)
        return default
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except Exception as exc:
        with _READ_ERR_LOCK:
            _READ_ERRORS[path] = str(exc)
        return default
    if isinstance(default, dict) and not isinstance(data, dict):
        with _READ_ERR_LOCK:
            _READ_ERRORS[path] = f"expected a JSON object, got {type(data).__name__}"
        return default
    with _READ_ERR_LOCK:
        _READ_ERRORS.pop(path, None)
    return data


def _current_read_errors():
    with _READ_ERR_LOCK:
        return {os.path.basename(p): msg
                for p, msg in _READ_ERRORS.items()
                if p in (CONFIG_FILE, SECRETS_FILE)}


# Serialises read-modify-write of config/secrets. ThreadingHTTPServer serves
# each request in its own thread, so two Upload clicks could interleave.
CONFIG_LOCK = threading.Lock()
_AUTH_LOCK = threading.Lock()
_AUTH_SESSION = None


def _write_json(path, data):
    """
    Atomic write: a uniquely-named temp file in the SAME directory, then
    os.replace.

    The old version used a fixed `path + ".tmp"`: two concurrent writers opened
    and truncated the same file, so one could publish the other's half-written
    JSON, and the loser raised FileNotFoundError on replace. Because _read_json
    swallows parse errors and returns the defaults, that corruption showed up as
    a silently EMPTY panel - which the next upload then pushed to the VM.
    """
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)) or ".",
                                   prefix=os.path.basename(path) + ".", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def load_config():
    cfg = _read_json(CONFIG_FILE, dict(DEFAULT_CONFIG))
    merged = dict(DEFAULT_CONFIG); merged.update(cfg or {}); return merged


def load_secrets():
    sec = _read_json(SECRETS_FILE, dict(DEFAULT_SECRETS))
    merged = dict(DEFAULT_SECRETS); merged.update(sec or {}); return merged


def save_config(cfg): _write_json(CONFIG_FILE, cfg)
def save_secrets(sec): _write_json(SECRETS_FILE, sec)


def write_web_url_file(url, base_dir=None):
    """Mirror the news-page link into web_url.txt (one line).

    The link lives in config_local.json, which is a long file; losing it there is
    easy. This file, next to panel_url.txt, is what open_web.cmd reads and what
    the panel prints at startup. Returns True when written.
    """
    path = os.path.join(base_dir or BASE_DIR, WEB_URL_FILE)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(str(url or "").strip())
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# gcloud helpers
# ---------------------------------------------------------------------------
GCLOUD_CANDIDATES = [
    r"$USERPROFILE\AppData\Local\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd",
    r"$USERPROFILE\AppData\Local\Google\Cloud SDK\google-cloud-sdk\bin\gcloud",
    r"C:\Program Files\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd",
    r"$LOCALAPPDATA\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd",
]


def _find_gcloud():
    found = shutil.which("gcloud")
    if found:
        return found
    localappdata = os.environ.get("LOCALAPPDATA", "")
    userprofile = os.environ.get("USERPROFILE", "")
    for cand in GCLOUD_CANDIDATES:
        if cand.startswith("$LOCALAPPDATA"):
            if not localappdata:
                continue
            cand = cand.replace("$LOCALAPPDATA", localappdata)
        if cand.startswith("$USERPROFILE"):
            if not userprofile:
                continue
            cand = cand.replace("$USERPROFILE", userprofile)
        if cand and os.path.isfile(cand):
            return cand
    return None


def gcloud_available():
    return _find_gcloud() is not None


def _kill_process_tree(proc):
    """
    Kill a process AND its children.

    On Windows gcloud is a .cmd wrapper: Popen creates cmd.exe, which starts
    python.exe as a grandchild that inherits the stdout/stderr pipes. Killing
    only `proc` leaves the grandchild holding those pipes, and the following
    communicate() then waits for EOF - so `timeout=25` measurably took 11+
    seconds longer, and `gcloud auth login` could hang the Authenticate button
    indefinitely. taskkill /T removes the whole tree.
    """
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=15)
        else:
            import signal
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


def run_gcloud(args, timeout=120, stdin_devnull=False, input_text=None):
    """
    Run gcloud and capture its output, bounding the call by `timeout`.

    `stdin_devnull` detaches stdin (DEVNULL). Commands that would otherwise stop
    and wait for interactive input - `gcloud auth login` asking for a
    verification code - then fail fast with a clear message instead of hanging
    until the timeout with no output for the user to act on.

    A plain subprocess.run(timeout=...) does NOT bound this on Windows (see
    _kill_process_tree), so the process is started explicitly and the whole tree
    is killed on timeout, after which the partial output is still returned -
    that is how the `gcloud auth login` URL reaches the panel.
    """
    gcloud = _find_gcloud()
    if not gcloud:
        return False, "", "gcloud not found. Install the Google Cloud CLI."
    cmd = [gcloud] + args
    stdin_arg = (subprocess.PIPE if input_text is not None
                 else (subprocess.DEVNULL if stdin_devnull else None))
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            stdin=stdin_arg,
            start_new_session=(os.name != "nt"),
        )
    except FileNotFoundError:
        return False, "", "gcloud not found. Install the Google Cloud CLI."
    except OSError as exc:
        # e.g. the interpreter could not spawn the process at all
        return False, "", f"Could not run gcloud: {exc}"
    try:
        out, err = proc.communicate(input=input_text, timeout=timeout)
        return proc.returncode == 0, out or "", err or ""
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        try:
            out, err = proc.communicate(timeout=15)
        except Exception:
            out, err = "", ""
        return False, out or "", (err or "Command timed out (still waiting?).")
    except Exception as exc:
        _kill_process_tree(proc)
        return False, "", f"Could not run gcloud: {exc}"


def get_project():
    ok, out, _ = run_gcloud(["config", "get-value", "project", "--quiet"])
    if ok and out.strip() and out.strip() != "(unset)":
        return out.strip()
    ok2, out2, _ = run_gcloud(["projects", "list", "--format=value(projectId)",
                               "--limit=1", "--quiet"], timeout=60)
    if ok2 and out2.strip():
        project = out2.strip().splitlines()[0].strip()
        run_gcloud(["config", "set", "project", project, "--quiet"], timeout=60)
        return project
    return None


def auth_status():
    if not gcloud_available():
        return {"installed": False, "authed": False, "account": None}
    ok, out, _ = run_gcloud(["auth", "list", "--filter=status:ACTIVE",
                             "--format=value(account)", "--quiet"], timeout=60)
    account = out.strip() if ok and out.strip() else None
    return {"installed": True, "authed": bool(account), "account": account}


def find_vm_zone():
    project = get_project()
    if not project:
        return None
    ok, out, _ = run_gcloud(
        ["compute", "instances", "list", "--filter=name=" + VM_NAME,
         "--format=value(zone)", "--quiet"], timeout=60)
    if ok and out.strip():
        zone = out.strip().splitlines()[0].strip()
        if "/" in zone:
            zone = zone.rstrip("/").split("/")[-1]
        return zone
    return None


def vm_status():
    zone = find_vm_zone()
    if not zone:
        return None
    ok, out, _ = run_gcloud(
        ["compute", "instances", "describe", VM_NAME, "--zone", zone,
         "--format=value(status)", "--quiet"], timeout=60)
    if ok and out.strip():
        return out.strip()
    return None


def ensure_vm_running(zone):
    """
    Make sure the VM is RUNNING before we try to SSH into it.

    A stopped instance reports TERMINATED; every SSH then fails with a raw
    gcloud error, which reads as a broken panel instead of "your server is
    switched off". Starting it takes ~20s and is a no-op when it is already up.
    Returns (ok, message).
    """
    status = (vm_status() or "").upper()
    if not status:
        return False, "Could not determine the server status."
    if status == "RUNNING":
        return True, ""
    if status in ("TERMINATED", "STOPPED", "SUSPENDED"):
        print(f"  server is {status} - starting it...")
        ok, out, err = run_gcloud(
            ["compute", "instances", "start", VM_NAME, "--zone", zone, "--quiet"],
            timeout=180)
        if not ok:
            return False, ("The server is %s and could not be started: %s"
                           % (status, (err or out).strip()[:300]))
        status = (vm_status() or "").upper()
        if status != "RUNNING":
            return False, ("The server was started but is still %s - try again in a "
                           "minute." % status)
        return True, ""
    if status in ("STAGING", "PROVISIONING", "REPAIRING"):
        return False, ("The server is %s - give it a minute and try again." % status)
    return True, ""


def get_vm_home(zone):
    ok, home, _ = run_gcloud([
        "compute", "ssh", "--zone", zone, VM_NAME,
        "--command", "printf '%s\\n' \"$HOME\"", "--quiet"], timeout=60)
    if ok and home:
        for line in reversed(home.splitlines()):
            cand = line.strip()
            if re.fullmatch(r"/[A-Za-z0-9._/\-]+", cand):
                return cand
    return ""


def fetch_vm_run_history():
    """Return (logs, error). A missing list and an unreachable VM are NOT the
    same thing, and the old version collapsed both into an empty list, so the UI
    could not tell "never ran" from "cannot reach the server"."""
    zone = find_vm_zone()
    if not zone:
        return [], "No server found."
    ok, out, err = run_gcloud([
        "compute", "ssh", "--zone", zone, VM_NAME,
        "--command", "cat ~/news_run_history.json 2>/dev/null || echo '[]'",
        "--quiet"], timeout=60)
    if not ok:
        return [], (err or out or "Could not read the run history.").strip()[:300]
    try:
        data = json.loads(out)
        return (data if isinstance(data, list) else []), ""
    except Exception:
        return [], "The run history on the server is not valid JSON."


def fetch_vm_cron_status():
    """
    Report what is actually scheduled.

    Two things the old version got wrong: it only inspected the USER crontab
    (so a working /etc/cron.d install read as "not installed"), and it treated
    the mere presence of a line as "armed" even when the cron daemon was dead.
    """
    zone = find_vm_zone()
    if not zone:
        return None
    ok_active, active, _ = run_gcloud([
        "compute", "ssh", "--zone", zone, VM_NAME,
        "--command", "systemctl is-active cron 2>/dev/null || true",
        "--quiet"], timeout=60)
    ok, out, _ = run_gcloud([
        "compute", "ssh", "--zone", zone, VM_NAME,
        "--command", ("crontab -l 2>/dev/null | grep -v '^[[:space:]]*#' | grep -F news_updater; "
                      "sudo cat /etc/cron.d/news-summer /etc/cron.d/news-winter "
                      "2>/dev/null | grep -v '^[[:space:]]*#' | grep -F news_updater; true"),
        "--quiet"], timeout=60)
    if not ok_active and not ok:
        return None
    active_lines = [ln.strip() for ln in (active or "").splitlines() if ln.strip()]
    cron_active = (active_lines[-1] if active_lines else "inactive") if ok_active else "unknown"
    cron_line = out.strip() if ok else ""
    installed = bool(cron_line)
    daemon_ok = cron_active == "active"
    return {
        # "active" only when jobs exist AND the daemon can run them.
        "active": "active" if (installed and daemon_ok) else "inactive",
        "installed": installed,
        "cron_daemon_active": cron_active,
        "cron_line": cron_line,
    }


# ---------------------------------------------------------------------------
# HTML dashboard
# ---------------------------------------------------------------------------
HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PortfolioNewsUpdater — Cloud</title>
<style>
  :root { --bg:#0f1115; --card:#1a1d24; --border:#2a2e38; --text:#e8eaf0;
          --muted:#8b90a0; --accent:#3b82f6; --ok:#22c55e; --err:#ef4444; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:-apple-system,Segoe UI,Roboto,sans-serif;
         background:var(--bg); color:var(--text); padding:16px; }
  h1 { font-size:22px; margin:4px 0 2px; }
  .sub { color:var(--muted); font-size:13px; margin-bottom:16px; }
  .card { background:var(--card); border:1px solid var(--border);
          border-radius:12px; padding:16px; margin-bottom:16px; }
  .card h2 { font-size:15px; margin:0 0 12px; }
  label { display:block; color:var(--muted); font-size:12px; margin:10px 0 4px; }
  input, select { width:100%; padding:12px; border-radius:8px;
                  border:1px solid var(--border); background:#12151c;
                  color:var(--text); font-size:15px; }
  .row { display:flex; gap:8px; flex-wrap:wrap; }
  .chip { display:inline-flex; align-items:center; gap:6px;
          background:#232733; border:1px solid var(--border);
          border-radius:20px; padding:6px 12px; font-size:14px; margin:4px; }
  .chip button { background:none; border:none; color:var(--err); font-size:16px; cursor:pointer; }
  button { border:none; border-radius:8px; padding:12px 16px; font-size:15px;
           font-weight:600; cursor:pointer; margin-top:8px; }
  .btn-primary { background:var(--accent); color:#fff; width:100%; }
  .btn-ghost { background:#232733; color:var(--text); }
  .btn-ok { background:#14532d; color:#fff; }
  .msg { display:none; padding:12px; border-radius:8px; margin-top:12px; font-size:14px; }
  .msg.ok { display:block; background:#13281a; color:var(--ok); }
  .msg.err { display:block; background:#2a1416; color:var(--err); }
  .status { padding:12px; border-radius:8px; background:#12151c; font-size:14px; margin-bottom:8px; }
  .status b { color:var(--text); }
  .status .dot { display:inline-block; width:10px; height:10px; border-radius:50%; margin-right:6px; }
  .dot.green { background:var(--ok); } .dot.red { background:var(--err); } .dot.gray { background:var(--muted); }
  .toggle { display:flex; align-items:center; justify-content:space-between; }
  .switch { position:relative; width:52px; height:30px; }
  .switch input { opacity:0; width:0; height:0; }
  .slider { position:absolute; inset:0; background:#2a2e38; border-radius:30px; transition:.3s; }
  .slider:before { content:""; position:absolute; height:22px; width:22px; left:4px; top:4px;
                   background:#fff; border-radius:50%; transition:.3s; }
  input:checked + .slider { background:var(--accent); }
  input:checked + .slider:before { transform:translateX(22px); }
  .hint { color:var(--muted); font-size:12px; margin-top:4px; }
  .log { background:#0a0c10; border:1px solid var(--border); border-radius:8px;
         padding:10px; font-family:monospace; font-size:12px; color:#9fe8a0;
         max-height:200px; overflow:auto; white-space:pre-wrap; margin-top:8px; }
  .tablewrap { overflow:auto; max-height:420px; border:1px solid var(--border);
               border-radius:8px; margin-top:12px; }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th, td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--border);
           white-space:nowrap; }
  th { position:sticky; top:0; background:#12151c; color:var(--muted); font-size:12px; }
  .badge { display:inline-block; padding:2px 8px; border-radius:10px; font-size:11px; font-weight:600; }
  .badge.ok { background:#14532d; color:#a7f3d0; }
  .badge.err { background:#7c2d12; color:#fecaca; }
  .badge.gray { background:#2a2e38; color:#cbd5e1; }
  /* A run whose output reader disconnected (closed window, killed pipe) is not
     a failure of the pipeline, so it gets its own colour. Painting it red
     trains you to ignore the red badge, which is worse than not showing it. */
  .badge.warn { background:#78350f; color:#fde68a; }
  /* The reason line under a run. The table used to show status only, so a
     failed run was a red badge with no explanation - the only way to find out
     what happened was to ask. */
  tr.detail td { color:var(--muted); font-size:12px; white-space:normal;
                 padding-top:0; padding-bottom:9px; }
  /* Tabs: the page had grown into one long scroll (deep search + 6 steps) */
  .tabs { display:flex; gap:6px; flex-wrap:wrap; margin:0 0 14px 0; }
  .tab { background:#232733; color:var(--muted); border:1px solid var(--border);
         border-bottom:2px solid transparent; border-radius:8px 8px 0 0;
         padding:9px 14px; font-size:13px; cursor:pointer; }
  .tab:hover { color:var(--text); }
  .tab.active { background:var(--card); color:var(--text); font-weight:600;
                border-bottom-color:var(--accent); }
  .tabpane { animation:none; }
  .empty { color:var(--muted); text-align:center; padding:24px; font-size:13px; }
  /* Links: the browser default (#0000EE) and :visited (#551A8B) are almost
     invisible on this dark theme - always specify both. */
  a, a:visited { color:#7db1ff; text-decoration:none; }
  a:hover { color:#a5c8ff; text-decoration:underline; }
  /* Per-row delete button (stored-news table) */
  .btn-x { background:transparent; border:1px solid var(--border); color:var(--muted);
           border-radius:6px; padding:1px 7px; font-size:13px; line-height:1.3;
           cursor:pointer; }
  .btn-x:hover { background:#7c2d12; border-color:#b45309; color:#fff; }
  .btn-x[disabled] { opacity:.45; cursor:default; }
</style>
</head>
<body>
  <h1>📰 PortfolioNewsUpdater — Cloud</h1>
  <div class="row" style="margin:4px 0 8px">
    <button class="btn-ok" id="webAppBtn" onclick="openWebApp()">🌐 Open news web app</button>
    <button class="btn-ghost" onclick="copyWebUrl()">📋 Copy link</button>
    <span class="status" id="webAppUrl" style="margin-bottom:0;flex:1">—</span>
  </div>
  <div class="sub">Searches SEC EDGAR (exact timestamps + 6-K/8-K exhibits), HKEX official filings, Chinese news (乐信/分期乐… via Google News zh, Eastmoney 股吧 &amp; 7x24 wires, DeepSeek Search, Tavily, official websites), and English ticker feeds (Yahoo Finance, Seeking Alpha, Substack, Google News, RSS) — entity-verifies, translates &amp; scores everything with AI, and pushes the top items to Telegram. Runs twice a day Mon–Fri at 00:00 ET (China morning) &amp; 09:15 ET (pre-open), auto-adjusted for DST.</div>
  <div class="tabs" id="tabbar">
    <button class="tab" data-tab="scan" onclick="showTab('scan')">🔎 Deep search</button>
    <button class="tab" data-tab="setup" onclick="showTab('setup')">⚙️ Setup &amp; schedule</button>
    <button class="tab" data-tab="news" onclick="showTab('news')">📰 News &amp; data</button>
    <button class="tab" data-tab="config" onclick="showTab('config')">🧩 Configuration</button>
  </div>

  <div class="msg" id="msg"></div>

  <div class="tabpane" id="pane-scan" style="display:none">
  <div class="card">
    <h2>🔎 Deep search — any ticker, one-off (nothing is saved)</h2>
    <div class="row" style="margin-bottom:8px">
      <input id="adhocTicker" placeholder="Ticker (e.g. BABA, PDD, FUTU…)" style="width:180px;text-transform:uppercase">
      <select id="adhocDays" style="width:170px">
        <option value="30">Last 1 month</option>
        <option value="75" selected>Last 2.5 months</option>
        <option value="120">Last 4 months</option>
        <option value="180">Last 6 months</option>
      </select>
      <button class="btn-ok" onclick="adhocScan()">🔎 Deep search now</button>
    </div>
    <div class="status" id="adhocStatus">Discover a company's brands, deep-search the recent past, score each article, and summarise the overall sentiment. Read-only: no database, no saved profile, no Telegram.</div>
    <div id="adhocResult"></div>
  </div>

  </div><!-- /pane -->
  <div class="tabpane" id="pane-setup" style="display:none">
  <div class="card">
    <h2>1. Connect to Google</h2>
    <div class="status" id="authStatus">Checking...</div>
    <button class="btn-ghost" onclick="authGoogle()">🔑 Authenticate to Google</button>
    <div id="authFlow" style="display:none;margin-top:10px">
      <div class="hint">1. Open this URL if your browser did not open it:</div>
      <input id="authUrl" readonly style="width:100%;font-size:11px;font-family:monospace">
      <div class="row" style="margin-top:8px">
        <input id="authCode" placeholder="2. Paste the verification code Google shows you" style="flex:1">
        <button class="btn-ok" onclick="submitAuthCode()">✔ Finish login</button>
      </div>
    </div>
    <div class="hint">Google asks you to copy a code back here. Nothing to type if the browser opened it and you already authorized.</div>
  </div>

  <div class="card">
    <h2>2. Your server</h2>
    <div class="status" id="vmStatus">—</div>
    <button class="btn-ok" onclick="createVM()">🖥️ Create/update free server</button>
    <button class="btn-ghost" onclick="refreshStatus()">↻ Refresh</button>
    <div class="hint">Uses the same free e2-micro VM as your price monitor.</div>
  </div>

  </div><!-- /pane -->
  <div class="tabpane" id="pane-config" style="display:none">
  <div class="card">
    <h2>3. Configuration</h2>
    <label>Stocks</label>
    <div class="row" id="chips"></div>
    <div class="row" style="margin-top:8px">
      <input id="tickerInput" placeholder="e.g. HUIZ, AAPL" style="flex:1">
      <button class="btn-ghost" onclick="addTicker()">Add</button>
    </div>
    <label>AI provider</label>
    <select id="aiProvider" onchange="aiProviderChanged()">
      <option value="deepseek">DeepSeek (cheap, reliable)</option>
      <option value="gemini">Gemini (free tier — $0)</option>
      <option value="openai">OpenAI</option>
    </select>
    <label>AI model</label>
    <input id="aiModel" type="text" placeholder="deepseek-v4-flash">
    <label>AI base URL</label>
    <input id="aiBase" type="text" placeholder="https://api.deepseek.com">
    <label>Telegram bot token</label>
    <input id="token" type="text" placeholder="123456789:AAH...">
    <label>Telegram chat id</label>
    <input id="chatid" type="text" placeholder="e.g. 123456789">
    <label>AI API key (DeepSeek / Gemini)</label>
    <input id="aikey" type="password" placeholder="paste your key">
    <label>Tavily API key (free: 1,000 news searches/month)</label>
    <input id="tavilyKey" type="password" placeholder="paste your free Tavily key (optional)">
    <label>EXA AI key (free: ~1,000 semantic searches/month)</label>
    <input id="exaKey" type="password" placeholder="paste your free EXA key (optional)">
    <label>DeepSeek Search key (optional — reuses the AI key when the provider is DeepSeek)</label>
    <input id="dsKey" type="password" placeholder="only needed if your AI provider is Gemini/OpenAI">
    <div class="row">
      <div class="status" id="tavilyUsage" style="flex:1;margin-bottom:0">Search budget — Tavily | EXA | DeepSeek: —</div>
      <button class="btn-ghost" onclick="reload('usage', loadUsage)" style="margin-top:0">↻ Check</button>
    </div>
    <label>Chinese names &amp; subsidiaries — ticker_meta (this is where the Chinese edge comes from)</label>
    <div class="row" style="margin-bottom:6px">
      <input id="metaTicker" placeholder="Ticker (e.g. CAAS)" style="width:120px;text-transform:uppercase">
      <button class="btn-ghost" onclick="fillMetaEditor($('metaTicker').value.trim().toUpperCase())">👁 Show what this ticker searches</button>
      <button class="btn-ok" onclick="applyMetaEdit()">✔ Apply to JSON below</button>
    </div>
    <div class="status" id="metaEditStatus">Pick a ticker to see the company names and subsidiaries the app really searches — including everything auto-discovery found. Edit the lines and press Apply.</div>
    <textarea id="metaEdit" rows="6" style="width:100%;padding:12px;border-radius:8px;border:1px solid var(--border);background:#12151c;color:var(--text);font-family:monospace;font-size:12px;"></textarea>
    <textarea id="tickerMeta" rows="8" style="width:100%;padding:12px;border-radius:8px;border:1px solid var(--border);background:#12151c;color:var(--text);font-family:monospace;font-size:13px;" placeholder='{"LX":{"name_zh":"乐信","name_en":"LexinFintech","aliases_zh":["乐信集团"],"subsidiaries_zh":["分期乐","桔子理财"]}}'></textarea>
    <div class="hint">Per ticker: Chinese name + aliases + subsidiary brands (e.g. LX → 分期乐). Used to search Google News zh-CN, Eastmoney, Baidu and Tavily. The English aliases are what make English coverage work ("Toyota" for Toyota Motor Corporation). Applying this editor makes the list <b>authoritative</b>: what is in the box is what the app uses, so a wrong auto-discovered name can be removed.</div>
    <div class="row">
      <div style="flex:1">
        <label>Push mode</label>
        <select id="pushMode" onchange="pushModeChanged()">
          <option value="all">All → push top-N by importance (cap below)</option>
          <option value="score">Only importance ≥ min score</option>
        </select>
      </div>
      <div style="flex:1">
        <label id="pushMinScoreLabel">Push min importance (1–10, score mode only)</label>
        <input id="pushMinScore" type="number" min="1" max="10" value="7">
      </div>
    </div>
    <div class="row">
      <div style="flex:1">
        <label>Push floor (both modes, kills ⭐1–4 noise)</label>
        <input id="pushMinImportance" type="number" min="1" max="10" value="5">
      </div>
      <div style="flex:1">
        <label>Max items per ticker per digest</label>
        <input id="pushMaxPerTicker" type="number" min="1" value="2">
      </div>
    </div>
    <div class="row">
      <div style="flex:1">
        <label>Web view URL (linked from the digest; blank = no link)</label>
        <input id="webUrl" type="url" placeholder="https://your-project.web.app">
      </div>
    </div>
    <div class="row">
      <div style="flex:1">
        <label>Hosted page access — Google emails (comma separated)</label>
        <input id="webEmails" type="text" placeholder="you@gmail.com">
      </div>
    </div>
    <div class="hint">Only these Google accounts may read the hosted archive once the Firestore rules are deployed (firestore.rules). Leave it empty and the page is readable by nobody — that is the fail-closed default.</div>
    <div class="row">
      <div style="flex:1">
        <label>News retention (days, rolling)</label>
        <input id="retentionDays" type="number" min="1" value="21">
      </div>
      <div style="flex:1">
        <label>Tavily max searches/day</label>
        <input id="tavilyDaily" type="number" min="1" value="15">
      </div>
    </div>
    <div class="row">
      <div style="flex:1">
        <label>Tavily max searches/month</label>
        <input id="tavilyMonthly" type="number" min="1" value="850">
      </div>
      <div style="flex:1">
        <label>Tavily skip if free sources found ≥ (items)</label>
        <input id="tavilyMinFree" type="number" min="0" value="4">
      </div>
    </div>
    <div class="row">
      <div style="flex:1">
        <label>DeepSeek Search max/day</label>
        <input id="deepseekDaily" type="number" min="1" value="100">
      </div>
      <div style="flex:1">
        <label>DeepSeek Search max/month</label>
        <input id="deepseekMonthly" type="number" min="1" value="2000">
      </div>
    </div>
    <div class="hint">DeepSeek Search is the cheap parallel source ($0.75 / 1,000 <b>successful</b> searches; empty results are free). One query per ticker per run plus the macro query, so the default cap costs well under $1/month. It uses the same DeepSeek key as the AI unless you paste a separate one above.</div>
    <div class="toggle" style="margin-top:14px">
      <span>Run the news updater (2x daily)</span>
      <label class="switch"><input type="checkbox" id="enabledToggle"><span class="slider"></span></label>
    </div>
    <button class="btn-primary" id="uploadBtn" onclick="uploadConfig()">🚀 Upload config to server</button>
    <div class="status" id="uploadStatus">—</div>
    <div class="row" style="margin-top:8px">
      <button class="btn-ok" onclick="runNow(false)">▶ Run now (test)</button>
      <button class="btn-ok" onclick="runNow(true)" title="Real run; if nothing is NEW it sends a 📊 snapshot of the current picture instead of nothing">📊 Run now + snapshot</button>
    </div>
    <div class="hint">Both buttons run the REAL updater (fetch + AI + Telegram). If nothing is new since the last run, no digest is sent (dedup) — the snapshot button always delivers the current picture.</div>
    <div class="hint">Uploading sends your stocks, AI settings and Telegram keys to the server <b>and reinstalls the schedule there</b> (it runs the setup script on the VM), so 2–5 minutes is normal — watch the status line above. You do <b>not</b> need a separate "Create/update free server" step for a config change.</div>
    <div class="log" id="cfgLog">Command output will appear here.</div>
  </div>

  </div><!-- /pane -->
  <div class="tabpane" id="pane-news" style="display:none">
  <div class="card">
    <h2>4. Schedule & run history</h2>
    <div class="status" id="cronStatus">—</div>
    <div class="row">
      <button class="btn-ghost" onclick="reload('cron', loadCron)">↻ Check schedule</button>
      <button class="btn-ok" onclick="runNow(false)">▶ Run now (test)</button>
      <button class="btn-ok" onclick="runNow(true)" title="Real run; if nothing is NEW it sends a 📊 snapshot of the current picture instead of nothing">📊 Run now + snapshot</button>
    </div>
    <div class="hint">Both buttons run the REAL updater (fetch + AI + Telegram). If nothing is new since the last run, no digest is sent (dedup) — the snapshot button always delivers the current picture.</div>
    <div class="log" id="log">Command output will appear here.</div>
    <div class="status" id="logStatus">—</div>
    <div id="logTableWrap"></div>
  </div>

  <div class="card">
    <h2>5. Stored news (last ~3 weeks, browsable)</h2>
    <div class="row" style="margin-bottom:8px">
      <input id="newsFilter" placeholder="Filter: ticker, category, title, source..." style="flex:1" onkeyup="renderNews()">
      <button class="btn-ghost" onclick="reload('news', loadNews)">📥 Load stored news</button>
      <button class="btn-ghost" onclick="translateAll()" title="Fill in English titles for stored items that have none (one batched AI call per ~25 headlines)">🌐 Translate missing</button>
      <button class="btn-ghost" onclick="purgeJunk()" title="Step 1: delete stored junk - naive/crap rows (never-pushed items scored <= 2), off-topic MACRO rows, claim-farming and quote-page filler, and never-pushed rows the relevance gate now rejects. Step 2: same-story duplicates, showing them before deleting. Rows you were sent are kept, except junk.">🧹 Purge junk &amp; duplicates</button>
      <button class="btn-ghost" onclick="regroupEvents()" title="One-off: ask the AI which stored rows describe the SAME event and keep one row per event. Use this to tidy rows written before one-row-per-event existed (e.g. one announcement stored from 12 outlets). Shows the plan before deleting; costs one AI call per ticker.">🧠 Collapse same-event rows (AI)</button>
    </div>
    <div class="status" id="newsStatus">Click "Load stored news" to fetch from the server.</div>
    <div class="hint">🇨🇳 marks a Chinese-language item. Click <b>EN</b> on a row to translate that one, or the <b>译</b> link to open the article through Google Translate.</div>
    <div id="newsTableWrap"></div>
    <div class="hint">Every item the updater found is stored here for ~3 weeks (rolling cleanup). Only the top-N by AI importance are pushed to Telegram.</div>
  </div>

  <div class="card">
    <h2>6. Company lookup (auto-discovered)</h2>
    <div class="row" style="margin-bottom:8px">
      <button class="btn-ghost" onclick="reload('lookup', loadLookup)">📖 Load company lookup</button>
      <button class="btn-ok" onclick="rediscover()">🔍 Re-discover subsidiaries now</button>
    </div>
    <div class="status" id="lookupStatus">Shows what the updater knows about each company: Chinese names, aliases, subsidiaries (分期乐, Temu…) and their websites. New tickers are looked up and populated automatically.</div>
    <textarea id="lookupView" rows="10" readonly style="width:100%;padding:12px;border-radius:8px;border:1px solid var(--border);background:#12151c;color:var(--text);font-family:monospace;font-size:12px;"></textarea>
    <div class="hint">This grows automatically (monthly re-search per ticker; new subsidiaries are alerted on Telegram). "Re-discover now" forces it immediately — costs ~1–2 Tavily searches + 1 AI call per ticker. To override anything, edit the Chinese names JSON in Step 3 — config overrides always win.</div>
  </div>

  </div><!-- /pane -->
<script>
let tickers = [];
let news = [];
function $(id){ return document.getElementById(id); }

// ---- tabs ----
function showTab(name){
  for(const p of document.querySelectorAll('.tabpane')){
    p.style.display = (p.id === 'pane-'+name) ? '' : 'none';
  }
  for(const b of document.querySelectorAll('.tab')){
    b.classList.toggle('active', b.dataset.tab === name);
  }
  try { localStorage.setItem('pn_tab', name); } catch(e) {}
  // Lazy per tab: each section loads only what it actually shows, and only the
  // first time. The mapping below follows where the elements really live:
  //   scan   : the ad-hoc form (no server state)
  //   setup  : auth status + VM status
  //   config : search-budget meter + the names/subsidiaries editor
  //   news   : schedule, run history, stored news, company lookup
  if(name === 'scan'){ once('status', refreshStatus); }
  // refreshStatus() fills BOTH the auth line and the VM line, so one key.
  if(name === 'setup'){ once('status', refreshStatus); }
  if(name === 'config'){ once('usage', loadUsage); once('meta', loadEffectiveMeta); }
  if(name === 'news'){
    once('cron', loadCron); once('logs', loadLogs);
    once('news', loadNews); once('lookup', loadLookup);
  }
}
function initTabs(){
  let want = 'scan';
  try { want = localStorage.getItem('pn_tab') || 'scan'; } catch(e) {}
  if(!document.getElementById('pane-'+want)) want = 'scan';
  showTab(want);
}
// Newline as a character code, NOT an escape sequence (triple-quoted Python string).
const NL = String.fromCharCode(10);
function showMsg(t, type){ const m=$('msg'); m.textContent=t; m.className='msg '+type;
  if(typeof clearTimeout === 'function') clearTimeout(window._msgTimer);
  window._msgTimer = setTimeout(()=>{ m.className='msg'; }, 8000); }
function numVal(v, dflt){
  if(v === undefined || v === null || v === '') return dflt;
  const n = Number(v);
  return isNaN(n) ? dflt : n;
}
function intField(id, dflt){
  const el = $(id);
  const raw = el ? String(el.value).trim() : '';
  if(raw === '') return dflt;
  const n = parseInt(raw, 10);
  return isNaN(n) ? dflt : n;
}
function errText(e, fallback){
  return String((e && e.message) ? e.message : (e || fallback || 'request failed'));
}

// The web-app link lives in the config (web_url) and in web_url.txt. These keep
// it one click away instead of buried among ~40 config keys.
let WEB_URL = '';
function setWebUrl(u){
  const raw = String(u || '').trim();
  WEB_URL = safeHref(raw);
  const b = $('webAppBtn');
  if (b) b.disabled = !WEB_URL;
  $('webAppUrl').textContent = WEB_URL || (raw ? 'Invalid web app URL (must start with http:// or https://)' : 'No web app link set - add it in the Configuration tab (Web view URL), or in config_local.json as the first key');
}
function openWebApp(){
  if (!WEB_URL || !safeHref(WEB_URL)){ showMsg('No valid http(s) web app link set yet - paste it into Configuration -> Web view URL.','err'); return; }
  window.open(WEB_URL, '_blank', 'noopener');
}
function copyWebUrl(){
  if (!WEB_URL){ showMsg('No web app link set yet.','err'); return; }
  if (navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(WEB_URL).then(
      () => showMsg('Copied: ' + WEB_URL, 'ok'),
      () => showMsg(WEB_URL, 'ok'));
  } else { showMsg(WEB_URL, 'ok'); }
}

function renderChips(){ const el=$('chips'); el.innerHTML='';
  tickers.forEach(t=>{ const c=document.createElement('span'); c.className='chip';
    c.innerHTML=t+' <button onclick="removeTicker(\\''+t+'\\')">&times;</button>'; el.appendChild(c); }); }
function addTicker(){ // Sanitize: only A-Z 0-9 . - (also blocks HTML/JS injection via quotes)
  const v = $('tickerInput').value.trim().toUpperCase().replace(/[^A-Z0-9.-]/g,'');
  if(v && !tickers.includes(v)){ tickers.push(v); renderChips(); } $('tickerInput').value=''; }
function removeTicker(t){ tickers=tickers.filter(x=>x!==t); renderChips(); }

async function api(path, body){
  const opts = body ? {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify(body)} : {};
  const r = await fetch(path, opts);
  // The panel answers a server-side failure with an HTML error page, so
  // r.json() blows up with "Unexpected token '<'" - a message that names
  // neither the endpoint nor the real problem.
  if(!r.ok){
    // Keep the server's explanation (e.g. "Refusing to save an empty
    // watchlist") instead of only "HTTP 400".
    let detail = '';
    try { const j = await r.json(); detail = (j && j.error) || ''; } catch(e) {}
    throw new Error(detail || (path + ' -> HTTP ' + r.status));
  }
  return r.json();
}

// Switching the provider auto-fills the correct base URL + a sensible model
// (Gemini has a real free tier - the $0 option for sharing the app).
function aiProviderChanged(){
  const p = $('aiProvider').value;
  if(p === 'gemini'){ $('aiBase').value = 'https://generativelanguage.googleapis.com/v1beta/openai'; $('aiModel').value = 'gemini-2.0-flash'; }
  else if(p === 'openai'){ $('aiBase').value = 'https://api.openai.com/v1'; $('aiModel').value = 'gpt-4o-mini'; }
  else { $('aiBase').value = 'https://api.deepseek.com'; $('aiModel').value = 'deepseek-v4-flash'; }
}

async function load(){
  const d = await api('/api/config');
  if(!d || !d.config){
    // Without this guard the next line throws "Cannot read properties of
    // undefined (reading 'tickers')", load() aborts, and the Setup and Config
    // tabs stay blank with no explanation - which looks exactly like "the tabs
    // are broken" rather than "the server did not answer".
    throw new Error('/api/config returned no config object (got: '
      + JSON.stringify(d === undefined ? null : d).slice(0, 120) + ')');
  }
  // Sanitize on load too - a hand-edited config_local.json could otherwise
  // inject into the chip onclick handlers.
  tickers = (d.config.tickers || []).map(t => String(t).toUpperCase().replace(/[^A-Z0-9.-]/g,'')).filter(Boolean);
  $('aiProvider').value = d.config.ai_provider || 'deepseek';
  $('aiModel').value = d.config.ai_model || 'deepseek-v4-flash';
  $('aiBase').value = d.config.ai_base_url || 'https://api.deepseek.com';
  $('enabledToggle').checked = !!d.config.enabled;
  // The server never sends real secrets any more - only a "configured" mask.
  // If the field is left untouched we send the mask back, which tells the
  // server to KEEP the stored key; typing a value replaces it.
  fillSecret('token', d.secrets.telegram_bot_token);
  fillSecret('chatid', d.secrets.telegram_chat_id);
  fillSecret('aikey', d.secrets.ai_api_key);
  fillSecret('tavilyKey', d.secrets.tavily_api_key);
  fillSecret('exaKey', d.secrets.exa_api_key);
  fillSecret('dsKey', d.secrets.deepseek_api_key);
  $('tickerMeta').value = JSON.stringify(d.config.ticker_meta || {}, null, 2);
  $('pushMode').value = d.config.push_mode || 'all';
  // Defaults come from the server's DEFAULT_CONFIG, so the three places that
  // used to disagree (2 vs 3, 30 vs 15, 900 vs 850) can no longer drift.
  const dflt = d.defaults || {};
  $('pushMinScore').value = numVal(d.config.push_min_score, numVal(dflt.push_min_score, 7));
  $('pushMinImportance').value = numVal(d.config.push_min_importance, numVal(dflt.push_min_importance, 5));
  $('pushMaxPerTicker').value = numVal(d.config.push_max_per_ticker, numVal(dflt.push_max_per_ticker, 2));
  $('webUrl').value = d.config.web_url || dflt.web_url || '';
  setWebUrl($('webUrl').value);
  const emails = d.config.web_allowed_emails || [];
  $('webEmails').value = Array.isArray(emails) ? emails.join(', ') : String(emails || '');
  $('retentionDays').value = numVal(d.config.news_retention_days, numVal(dflt.news_retention_days, 21));
  $('tavilyDaily').value = numVal(d.config.tavily_max_daily_searches, numVal(dflt.tavily_max_daily_searches, 30));
  $('tavilyMonthly').value = numVal(d.config.tavily_max_monthly_searches, numVal(dflt.tavily_max_monthly_searches, 900));
  $('tavilyMinFree').value = numVal(d.config.tavily_min_free_items, numVal(dflt.tavily_min_free_items, 4));
  window._exaDaily = numVal(d.config.exa_max_daily_searches, numVal(dflt.exa_max_daily_searches, 32));
  window._exaMonthly = numVal(d.config.exa_max_monthly_searches, numVal(dflt.exa_max_monthly_searches, 980));
  $('deepseekDaily').value = numVal(d.config.deepseek_max_daily_searches, numVal(dflt.deepseek_max_daily_searches, 100));
  $('deepseekMonthly').value = numVal(d.config.deepseek_max_monthly_searches, numVal(dflt.deepseek_max_monthly_searches, 2000));
  window._dsDaily = intField('deepseekDaily', 100);
  window._dsMonthly = intField('deepseekMonthly', 2000);
  // These have no input in the form, but they are real settings: carry the
  // current values through the upload so they are not silently reset.
  window._lookback = numVal(d.config.initial_lookback_hours, numVal(dflt.initial_lookback_hours, 24));
  window._maxItems = numVal(d.config.max_items_per_run, numVal(dflt.max_items_per_run, 40));
  window._maxDigest = numVal(d.config.max_digest_items, numVal(dflt.max_digest_items, 10));
  // Carried through so an upload does not silently reset a hand-tuned value
  // (the server preserves keys it is not sent; this used to be hardcoded 30).
  window._refreshDays = numVal(d.config.lookup_refresh_days, numVal(dflt.lookup_refresh_days, 30));
  const readErrors = d.read_errors || {};
  if (Object.keys(readErrors).length){
    // The file EXISTS but could not be parsed. Every field below is blank as a
    // result, so let nothing write that emptiness back over the real config.
    const bad = Object.keys(readErrors).join(', ');
    window._configBroken = true;
    const btn = $('uploadBtn');
    if (btn){ btn.disabled = true; btn.title = 'Fix '+bad+' first'; }
    showMsg('⚠️ ' + bad + ' could not be read (' + readErrors[Object.keys(readErrors)[0]] +
      '). Upload is disabled so your saved watchlist and keys are not overwritten. ' +
      'Fix the file (UTF-8 without BOM, valid JSON) and reload this panel.', 'err');
  }
  renderChips();
  pushModeChanged();
  // NOTHING else loads here on purpose. Every one of these calls shells out to
  // gcloud over ssh, and /api/status alone measured ~8 SECONDS. Firing five of
  // them on page load made the panel feel broken (and they contend for the same
  // gcloud). Each tab loads its own data the first time it is opened instead -
  // see showTab()/once().
  initTabs();
}

// Fetch something the first time it is needed, then remember it. Keeps the
// per-tab gcloud round-trips down to one visit instead of every page load.
const _loaded = {};
function once(key, fn){
  if(_loaded[key]) return;
  _loaded[key] = true;
  try {
    const res = fn();
    if(res && typeof res.catch === 'function'){
      res.catch(() => { _loaded[key] = false; });
    }
  } catch(e) { _loaded[key] = false; }
}
function reload(key, fn){ _loaded[key] = true; fn(); }

// A secret input: show a placeholder when one is stored, and mark it so save()
// knows the user did not replace it.
const SECRET_MASK = '__KEEP__';
function fillSecret(id, value){
  const el = $(id);
  el.value = (value === SECRET_MASK) ? '' : (value || '');
  el.placeholder = (value === SECRET_MASK) ? '•••••••• (saved - type to replace)' : '';
  el.dataset.saved = (value === SECRET_MASK) ? '1' : '';
  // A field the user has TOUCHED is no longer "the stored value". Without this
  // flag, emptying a masked field returned the mask again, so a leaked token
  // could never be cleared from the panel.
  el.dataset.dirty = '';
  el.oninput = function(){
    el.dataset.dirty = '1';
    if (el.dataset.saved === '1' && !el.value.trim()) {
      el.placeholder = '⚠️ will clear saved key on upload (reload to keep)';
    }
  };
}
function secretValue(id){
  const el = $(id);
  const v = el.value.trim();
  if (!el.dataset.dirty && !v && el.dataset.saved) return SECRET_MASK;
  return v;                       // typed value, or a deliberate clear
}
function pushModeChanged(){
  // push_min_score is only consulted in "score" mode. Showing it enabled in
  // "all" mode made a raised threshold look like a broken gate.
  const mode = $('pushMode').value;
  const box = $('pushMinScore');
  const label = $('pushMinScoreLabel');
  const score = (mode === 'score');
  box.disabled = !score;
  box.style.opacity = score ? '1' : '.45';
  if (label) label.textContent = score
    ? 'Push min importance (1–10, score mode)'
    : 'Push min importance (ignored in "all" mode)';
}

async function refreshStatus(){
  let d;
  try { d = await api('/api/status'); }
  catch(e){
    $('authStatus').innerHTML = '<span class="dot red"></span><b>Status check failed:</b> '+escapeHtml(errText(e));
    $('vmStatus').textContent = '—';
    throw e;
  }
  const a = $('authStatus');
  if(!d.gcloud){ a.innerHTML='<span class="dot red"></span><b>Google CLI not installed.</b>'; }
  else if(d.auth && d.auth.authed){ a.innerHTML='<span class="dot green"></span><b>Connected as:</b> '+escapeHtml(d.auth.account||'?'); }
  else { a.innerHTML='<span class="dot gray"></span><b>Not connected.</b>'; }
  const v = $('vmStatus');
  if(d.vm === null){ v.textContent = '— (create your free server below)'; }
  else { v.innerHTML = '<span class="dot '+(d.vm==='RUNNING'?'green':'gray')+'"></span><b>Server status:</b> '+escapeHtml(d.vm); }
}

async function authGoogle(){
  showMsg('Starting Google login...','ok');
  $('authFlow').style.display = 'none';
  let d;
  try { d = await api('/api/auth', {}); }
  catch(e){ showMsg('❌ '+errText(e, 'Could not start login'), 'err'); return; }
  if(d.authed){ showMsg('✅ Already connected'+(d.account?' as '+d.account:''),'ok'); refreshStatus().catch(()=>{}); return; }
  if(d.url){
    $('authUrl').value = d.url;
    $('authFlow').style.display = 'block';
    showMsg('Open the URL below, then paste the code Google gives you.','ok');
  } else {
    showMsg('❌ Could not start the login'+(d.output?': '+d.output.slice(0,160):''),'err');
  }
}

async function submitAuthCode(){
  const code = ($('authCode').value || '').trim();
  if(!code){ showMsg('Paste the verification code first.','err'); return; }
  showMsg('Finishing login...','ok');
  let d;
  try { d = await api('/api/auth_code', {code}); }
  catch(e){ showMsg('❌ '+errText(e, 'login failed'), 'err'); return; }
  if(d.ok){ showMsg('✅ Connected'+(d.account?' as '+d.account:''),'ok'); $('authFlow').style.display='none'; }
  else { showMsg('❌ '+(d.error||'login failed'),'err'); }
  refreshStatus().catch(()=>{});
}

async function createVM(){
  showMsg('Creating/updating your free server...','ok');
  let d;
  try { d = await api('/api/create_vm', {}); }
  catch(e){ d = { ok:false, error:errText(e, 'create VM failed'), output:'' }; }
  $('log').textContent = d.output || d.error || '';
  showMsg(d.ok ? '✅ Server ready!' : '❌ '+(d.error||'create VM failed'), d.ok?'ok':'err');
  refreshStatus().catch(()=>{}); }

async function uploadConfig(){
  if (window._configBroken){
    showMsg('Not uploading: the saved configuration could not be read. Fix the file and reload the panel first.', 'err');
    return;
  }
  if (!tickers.length){
    showMsg('Add at least one ticker before uploading (an empty watchlist is refused).', 'err');
    return;
  }
  const secretIds = [['token','Telegram bot token'],['chatid','Telegram chat ID'],
    ['aikey','AI API key'],['tavilyKey','Tavily API key'],
    ['exaKey','EXA API key'],['dsKey','DeepSeek API key']];
  const clearing = secretIds.filter(([id]) => $(id).dataset.saved === '1' && secretValue(id) === '')
    .map(([,lbl]) => lbl);
  if (clearing.length && !confirm('You cleared saved secret(s): ' + clearing.join(', ')
      + '.' + NL + NL + 'Continue and erase them? (Cancel to keep your saved keys.)')) {
    return;
  }
  let tickerMeta = {};
  try { tickerMeta = JSON.parse($('tickerMeta').value || '{}'); }
  catch(e){ showMsg('❌ ticker_meta is not valid JSON: '+e.message, 'err'); return; }
  const btn = $('uploadBtn');
  const label = btn ? btn.textContent : '';
  const started = Date.now();
  // The upload copies the code AND runs setup_cloud.sh on the VM (apt + pip +
  // cron), so it routinely takes minutes. Without a live status the panel looked
  // frozen for the whole time and there was no way to tell "working" from
  // "hung" - the only output went to the log box in the Setup tab.
  if(btn){ btn.disabled = true; btn.textContent = '⏳ Uploading…'; }
  const tick = setInterval(() => {
    const s = Math.round((Date.now() - started) / 1000);
    const el = $('uploadStatus');
    if(el) el.textContent = '⏳ Uploading to the server… ' + s + 's elapsed. '
      + 'Copying the code and reinstalling the schedule on the VM is normal to take 2–5 minutes.';
  }, 1000);
  const el0 = $('uploadStatus');
  if(el0) el0.textContent = '⏳ Uploading to the server…';
  showMsg('Uploading to server...','ok');
  const sentSecrets = {
    token: secretValue('token'), chatid: secretValue('chatid'),
    aikey: secretValue('aikey'), tavilyKey: secretValue('tavilyKey'),
    exaKey: secretValue('exaKey'), dsKey: secretValue('dsKey'),
  };
  let d;
  try {
    d = await api('/api/upload', {
      tickers, enabled: $('enabledToggle').checked,
      ai_provider: $('aiProvider').value, ai_model: $('aiModel').value.trim(),
      ai_base_url: $('aiBase').value.trim(),
      telegram_bot_token: sentSecrets.token, telegram_chat_id: sentSecrets.chatid,
      ai_api_key: sentSecrets.aikey, tavily_api_key: sentSecrets.tavilyKey,
      exa_api_key: sentSecrets.exaKey, deepseek_api_key: sentSecrets.dsKey,
      ticker_meta: tickerMeta,
      push_mode: $('pushMode').value, push_min_score: intField('pushMinScore', 7),
      push_min_importance: intField('pushMinImportance', 5),
      push_max_per_ticker: intField('pushMaxPerTicker', 2),
      web_url: ($('webUrl').value||'').trim(),
      web_allowed_emails: ($('webEmails').value||'').trim(),
      news_retention_days: intField('retentionDays', 21),
      tavily_max_daily_searches: intField('tavilyDaily', 30),
      tavily_max_monthly_searches: intField('tavilyMonthly', 900),
      tavily_min_free_items: intField('tavilyMinFree', 4),
      deepseek_max_daily_searches: intField('deepseekDaily', 100),
      deepseek_max_monthly_searches: intField('deepseekMonthly', 2000),
      initial_lookback_hours: window._lookback != null ? window._lookback : undefined,
      max_items_per_run: window._maxItems != null ? window._maxItems : undefined,
      max_digest_items: window._maxDigest != null ? window._maxDigest : undefined,
      lookup_refresh_days: window._refreshDays != null ? window._refreshDays : undefined,
    });
  } catch(e) {
    d = { ok:false, error:errText(e) };
  } finally {
    clearInterval(tick);
    if(btn){ btn.disabled = false; btn.textContent = label || '🚀 Upload config to server'; }
  }
  const secs = Math.round((Date.now() - started) / 1000);
  if(d.ok || d.saved_locally){
    for(const [id] of secretIds){
      const sv = sentSecrets[id];
      fillSecret(id, sv ? SECRET_MASK : '');
    }
  }
  writeLog(d.output || d.error || '');
  setWebUrl($('webUrl').value);
  const st = $('uploadStatus');
  if(st){
    st.textContent = d.ok
      ? '✅ Uploaded in ' + secs + 's — the server is running this config and its schedule has been reinstalled.'
      : '❌ Upload failed after ' + secs + 's: ' + (d.error || 'unknown error');
  }
  showMsg(d.ok ? '✅ Config uploaded!' : '❌ '+(d.error||'upload failed'), d.ok?'ok':'err');
  loadCron().catch(()=>{}); loadNews().catch(()=>{}); }

// The upload and the run buttons are reachable from two tabs; the output goes to
// whichever log boxes exist so the user never has to hunt in another tab.
function writeLog(text){
  ['log','cfgLog'].forEach(id => { const el = $(id); if(el) el.textContent = text; });
}

function configTabVisible(){
  const p = $('pane-config');
  return !!(p && p.style.display !== 'none');
}

async function loadUsage(){
  let d;
  try { d = await api('/api/tavily'); }
  catch(e){ $('tavilyUsage').textContent = 'Usage: ❌ '+errText(e); throw e; }
  if(!d.ok){ $('tavilyUsage').textContent = 'Usage: ❌ '+(d.error||'?'); return; }
  const u = d.usage || {};
  const tv = u.tavily || {}, ex = u.exa || {}, ds = u.deepseek || {};
  const td = intField('tavilyDaily', 30), tm = intField('tavilyMonthly', 900);
  const ed = numVal(window._exaDaily, 32), em = numVal(window._exaMonthly, 980); // EXA caps (from your config)
  const dd = intField('deepseekDaily', numVal(window._dsDaily, 100));
  const dm = intField('deepseekMonthly', numVal(window._dsMonthly, 2000));
  $('tavilyUsage').textContent = 'Tavily: '+(tv.count||0)+'/'+td+' today · '+(tv.month_count||0)+'/'+tm+' mo ('+(tm?Math.round(100*(tv.month_count||0)/tm):0)+'% used)'
    + ' | EXA: '+(ex.count||0)+'/'+ed+' today · '+(ex.month_count||0)+'/'+em+' mo ('+(em?Math.round(100*(ex.month_count||0)/em):0)+'% used)'
    + ' | DeepSeek: '+(ds.count||0)+'/'+dd+' today · '+(ds.month_count||0)+'/'+dm+' mo ('+(dm?Math.round(100*(ds.month_count||0)/dm):0)+'% used)';
}

async function loadNews(){
  $('newsStatus').textContent = 'Fetching stored news from the server...';
  let d;
  try { d = await api('/api/news'); }
  catch(e){ $('newsStatus').textContent = '❌ '+errText(e, 'could not fetch news'); throw e; }
  if(!d.ok){ $('newsStatus').textContent = '❌ '+(d.error||'could not fetch news'); return; }
  news = d.news || [];
  $('newsStatus').textContent = news.length + ' stored item(s) (last ~3 weeks).';
  renderNews();
}

async function purgeJunk(){
  // Step 1: low-quality stored items (never-pushed, scored <= 2). Safe.
  if(!confirm('Step 1 of 2 - delete STORED (never-pushed) items scored <= 2? This cleans out old filter-gap junk (Heineken for LX, etc.). Pushed items and higher-scored stored items are kept.')) return;
  $('newsStatus').textContent = '🧹 Purging low-quality items...';
  let a;
  try { a = await api('/api/purge_junk', {}); }
  catch(e){ $('newsStatus').textContent = '❌ '+errText(e, 'junk purge failed'); return; }
  if(!a.ok){ $('newsStatus').textContent = '❌ '+(a.error||'junk purge failed'); return; }

  // Step 2: duplicate stories. Sized with a DRY RUN first - a purge can remove
  // a large share of the archive, so it must never run unseen.
  $('newsStatus').textContent = '🔍 Checking for duplicate stories...';
  let b;
  try { b = await api('/api/purge_duplicates', {dry:true}); }
  catch(e){ $('newsStatus').textContent = '✅ '+a.output+' | ❌ '+errText(e, 'duplicate check failed'); loadNews().catch(()=>{}); return; }
  if(!b.ok){ $('newsStatus').textContent = '✅ '+a.output+' | ❌ '+(b.error||'duplicate check failed'); loadNews().catch(()=>{}); return; }
  const m = /ROWS=([0-9]+)/.exec(b.output||'');
  const n = m ? parseInt(m[1],10) : 0;
  if(!n){ $('newsStatus').textContent = '✅ '+a.output+' | ✅ No duplicate stories found.'; loadNews().catch(()=>{}); return; }
  const preview = (b.output||'').slice(0, 1200);
  if(!confirm('Step 2 of 2 - found '+n+' row(s) that are the SAME story stored more than once. Keep the best copy of each and delete the rest? Rows that were pushed to Telegram are never deleted. Preview: '+preview)) return;

  $('newsStatus').textContent = '🧹 Removing duplicates...';
  let c;
  try { c = await api('/api/purge_duplicates', {dry:false}); }
  catch(e){ $('newsStatus').textContent = '❌ '+errText(e, 'duplicate purge failed'); return; }
  $('newsStatus').textContent = c.ok ? ('✅ '+a.output+' | '+c.output) : '❌ '+(c.error||'duplicate purge failed');
  loadNews().catch(()=>{});
}

// One-off archive tidy for the rows written BEFORE one-row-per-event existed:
// the same announcement stored from a dozen outlets cannot be merged by any
// mechanical rule (they are worded too differently), so the AI groups them.
async function regroupEvents(){
  $('newsStatus').textContent = '🔍 Asking the AI which stored rows are the same event...';
  let b;
  try { b = await api('/api/regroup_events', {dry:true}); }
  catch(e){ $('newsStatus').textContent = '❌ '+errText(e, 'regroup failed'); return; }
  if(!b.ok){ $('newsStatus').textContent = '❌ '+(b.error||'regroup failed'); return; }
  const m = /ROWS=([0-9]+)/.exec(b.output||'');
  const n = m ? parseInt(m[1],10) : 0;
  if(!n){
    $('newsStatus').textContent = '✅ Every stored story is already a distinct event (nothing to merge).';
    return;
  }
  const preview = (b.output||'').slice(0, 1200);
  const pushed = (b.output||'').indexOf('[P]') !== -1;
  if(!confirm('The AI found '+n+' row(s) that are the SAME event as another stored row'
      +(pushed?' (including some that were pushed)':'')+'.'+NL+NL+'Keep one row per event and delete the rest?'+NL+NL+preview)) return;
  $('newsStatus').textContent = '🧠 Merging same-event rows...';
  let c;
  try { c = await api('/api/regroup_events', {dry:false}); }
  catch(e){ $('newsStatus').textContent = '❌ '+errText(e, 'regroup failed'); return; }
  $('newsStatus').textContent = c.ok ? ('✅ '+(c.output||'').split(NL).pop()) : '❌ '+(c.error||'regroup failed');
  loadNews().catch(()=>{});
}

function renderNews(){
  const q = $('newsFilter').value.trim().toLowerCase();
  const rows = news.filter(n => !q || JSON.stringify(n).toLowerCase().includes(q));
  if(!rows.length){ $('newsTableWrap').innerHTML = '<div class="empty">No stored news (or filter matches nothing).</div>'; return; }
  let html = '';
  for(const n of rows){
    const idx = news.indexOf(n);
    const raw = n.title_raw || '';
    const en = n.title_en || '';
    // Show the English title when we have one, and keep the original Chinese
    // underneath - the translation is a convenience, not a replacement.
    const title = en || raw;
    const untranslated = !en || en === raw;
    const imp = n.importance!=null ? '⭐'+escapeHtml(n.importance) : '—';
    const pushed = n.pushed ? '<span class="badge ok">pushed</span>' : '<span class="badge gray">stored</span>';
    const src = (n.source||'') + (n.lang==='zh' ? ' 🇨🇳' : '');
    // On-demand English for one row (no DB write).
    const enBtn = (n.lang==='zh' && untranslated && raw)
      ? ' <button class="btn-x" title="Translate this headline to English" onclick="translateRow('+idx+')">EN</button>' : '';
    // Google Translate proxy for the ARTICLE (works on any site, no API key).
    const safeUrl = safeHref(n.url);
    const gt = (safeUrl && n.lang==='zh')
      ? ' <a class="btn-x" style="text-decoration:none" target="_blank" rel="noopener" title="Open this article through Google Translate" '+
        'href="https://translate.google.com/translate?sl=auto&tl=en&u='+encodeURIComponent(safeUrl)+'">译</a>' : '';
    const zhSub = (raw && en && en !== raw)
      ? '<div style="color:var(--muted);font-size:11px">'+escapeHtml(raw.slice(0,110))+'</div>' : '';
    // One row per EVENT now: show how many outlets carried it, and the other
    // outlets' headlines on hover, so a merged story still looks well-sourced.
    const outlets = parseInt(n.sources_count, 10) || 1;
    const outletBadge = outlets > 1
      ? ' <span class="badge" title="'+escapeHtml(n.also_seen||'')+'">'+escapeHtml(outlets)+' outlets</span>' : '';
    html += '<tr><td><button class="btn-x" title="Delete this item from the stored news" '+
      'onclick="deleteNews('+idx+')">✕</button></td>'+
      '<td>'+escapeHtml(n.first_seen||'')+'</td><td>'+escapeHtml(n.ticker||'')+'</td>'+
      '<td>'+escapeHtml(src)+'</td><td>'+escapeHtml(n.category||'')+'</td><td>'+imp+'</td>'+
      '<td>'+pushed+'</td><td>'+(safeUrl?'<a href="'+escapeHtml(safeUrl)+'" target="_blank" rel="noopener">'+escapeHtml(title)+'</a>':escapeHtml(title))+
      enBtn+gt+outletBadge+zhSub+'</td></tr>';
  }
  $('newsTableWrap').innerHTML = '<div class="tablewrap"><table><thead><tr><th></th><th>Seen (ET)</th><th>Ticker</th><th>Source</th><th>Cat</th><th>Imp</th><th>Status</th><th>Title</th></tr></thead><tbody>'+html+'</tbody></table></div>';
}

// Translate ONE row on demand (display only - the server does not touch the DB).
async function translateRow(idx){
  const n = news[idx];
  if(!n) return;
  const text = n.title_en && n.title_en !== n.title_raw ? n.title_en : (n.title_raw || '');
  if(!text) return;
  $('newsStatus').textContent = 'Translating...';
  let d;
  try { d = await api('/api/translate', {texts:[text]}); }
  catch(e){ $('newsStatus').textContent = '❌ '+errText(e, 'translation failed'); return; }
  if(d.ok && d.translations && d.translations[0]){
    n.title_en = d.translations[0];
    $('newsStatus').textContent = '✅ Translated.';
    renderNews();
  } else {
    $('newsStatus').textContent = '❌ '+(d.error||'translation failed');
  }
}

// Bulk: fill in English titles for stored items that have none (server-side).
async function translateAll(){
  $('newsStatus').textContent = 'Translating stored headlines (one AI call per ~25 items)...';
  let d;
  try { d = await api('/api/translate_stored', {limit:150}); }
  catch(e){ $('newsStatus').textContent = '❌ '+errText(e, 'translation failed'); return; }
  $('newsStatus').textContent = d.ok
    ? '✅ Translated '+d.translated+' of '+d.considered+' item(s).'
    : '❌ '+(d.error||'translation failed');
  if(d.ok) loadNews().catch(()=>{});
}

async function deleteNews(idx){
  const n = news[idx];
  if(!n) return;
  const title = (n.title_en || n.title_raw || '').slice(0, 90);
  let msg = 'Delete this stored item?'+NL+NL+title+NL+NL+
            (n.ticker||'')+' - '+(n.source||'')+' - '+(n.first_seen||'');
  if(n.pushed) msg += NL+NL+'It was already PUSHED to Telegram. This also clears the '+
                      'dedup memory for it, so the same story can reach you again '+
                      'if it is re-reported.';
  else msg += NL+NL+'It was never pushed, so this only removes it from the browser view.';
  if(!confirm(msg)) return;
  $('newsStatus').textContent = 'Deleting item on the server...';
  let d;
  try {
    d = await api('/api/delete_news', {ticker:n.ticker, source:n.source,
                                       item_hash:n.item_hash, pushed: n.pushed?1:0});
  } catch(e) {
    $('newsStatus').textContent = '❌ '+errText(e, 'delete failed');
    return;
  }
  if(d.ok){
    // Re-resolve by object reference so concurrent deletions never splice the wrong row.
    const curIdx = news.indexOf(n);
    if(curIdx >= 0) news.splice(curIdx, 1);
    $('newsStatus').textContent = '✅ Deleted. '+news.length+' stored item(s) left.';
    renderNews();
  } else {
    $('newsStatus').textContent = '❌ '+(d.error||'delete failed');
  }
}

async function loadEffectiveMeta(){
  let d;
  try { d = await api('/api/effective_meta'); }
  catch(e){ throw e; }
  if(!d.ok || !d.meta){ return; }
  window._effective = d.meta;
  const t = $('metaTicker').value.trim().toUpperCase();
  if(t && d.meta[t]) fillMetaEditor(t);
}

// Show what the app REALLY searches for a ticker: the user's config merged
// with everything auto-discovery found. Previously the box showed only the
// user's own config, which is why it looked empty for HUIZ/YB/CAAS/LU while
// the app was in fact searching discovered subsidiaries for them.
function fillMetaEditor(ticker){
  const m = (window._effective || {})[ticker];
  const box = $('metaEdit');
  if(!m){ box.value = ''; $('metaEditStatus').textContent = 'No profile known for '+ticker+' yet - run the updater once.'; return; }
  const show = (list) => (list && list.length) ? list.join(', ') : '';
  const subs = [].concat(m.subsidiaries_zh || [], m.subsidiaries_other || []);
  box.value = [
    'name_zh: ' + (m.name_zh || ''),
    'name_en: ' + (m.name_en || ''),
    'aliases_zh (comma separated): ' + show(m.aliases_zh),
    'aliases_en (comma separated): ' + show(m.aliases_en),
    'subsidiaries (comma separated): ' + show(subs),
    'website: ' + (m.website || ''),
    'hk_code (HK listing, e.g. 06623): ' + (m.hk_code || '')
  ].join(NL);
  const zh = (m.search_terms_zh || []).join(' / ');
  $('metaEditStatus').innerHTML =
    '<b>Actually searching '+escapeHtml(ticker)+' with:</b> '+escapeHtml(zh)+
    (m.search_terms_en && m.search_terms_en.length ? '<br>EN: '+escapeHtml(m.search_terms_en.join(' / ')) : '')+
    '<br><span style="color:var(--muted)">Applying this box makes it AUTHORITATIVE for '+escapeHtml(ticker)+
    ': delete a name and it is removed from the search (an empty line clears that list).</span>';
}

// Turn the editor back into the ticker_meta JSON shape and merge it into the box.
function applyMetaEdit(){
  const t = $('metaTicker').value.trim().toUpperCase();
  if(!t){ showMsg('Type a ticker first.','err'); return; }
  const lines = {};
  for(const line of $('metaEdit').value.split(NL)){
    const i = line.indexOf(':');
    if(i > 0){
      const rawKey = line.slice(0,i).trim().toLowerCase();
      const paren = rawKey.indexOf('(');
      const key = (paren > 0 ? rawKey.slice(0, paren) : rawKey).trim();
      lines[key] = line.slice(i+1).trim();
    }
  }
  let meta = {};
  try { meta = JSON.parse($('tickerMeta').value || '{}'); } catch(e){ meta = {}; }
  const split = (s) => String(s||'').split(',').map(x=>x.trim()).filter(Boolean);
  const subs = split(lines['subsidiaries']);
  const entry = Object.assign({}, meta[t] || {});
  // The editor shows the EFFECTIVE profile (config + discovery), so applying it
  // is an explicit "this is the truth" action: `authoritative` makes the server
  // REPLACE the list fields instead of unioning them. Without it a wrong
  // auto-discovered alias could never be deleted - clearing the line did
  // nothing, while the panel said "your entries always win".
  entry.authoritative = true;
  if (lines['name_zh'] !== undefined) entry.name_zh = lines['name_zh'];
  if (lines['name_en'] !== undefined) entry.name_en = lines['name_en'];
  if (lines['aliases_zh'] !== undefined) entry.aliases_zh = split(lines['aliases_zh']);
  if (lines['aliases_en'] !== undefined) entry.aliases_en = split(lines['aliases_en']);
  if (lines['subsidiaries'] !== undefined){
    // Keep Chinese and Latin names in the right buckets.
    entry.subsidiaries_zh = subs.filter(s => /[\u4e00-\u9fff]/.test(s));
    entry.subsidiaries_other = subs.filter(s => !/[\u4e00-\u9fff]/.test(s));
  }
  if (lines['website'] !== undefined) entry.website = lines['website'];
  if (lines['hk_code'] !== undefined) entry.hk_code = lines['hk_code'].replace(/[^0-9]/g, '');
  meta[t] = entry;
  $('tickerMeta').value = JSON.stringify(meta, null, 2);
  showMsg('✅ '+t+' updated in the JSON below. Press "Upload config to server" to apply.', 'ok');
}

async function adhocScan(){
  const t = ($('adhocTicker').value || '').trim().toUpperCase().replace(/[^A-Z0-9.-]/g,'');
  if(!t){ showMsg('Type a ticker first.','err'); return; }
  const days = $('adhocDays').value || 75;
  $('adhocStatus').textContent = 'Scanning '+t+' (discovery + deep search + AI). This takes 1-3 minutes...';
  $('adhocResult').innerHTML = '';
  let d;
  try { d = await api('/api/adhoc_scan', {ticker:t, days:days}); }
  catch(e){ $('adhocStatus').textContent = '❌ '+errText(e, 'scan failed'); return; }
  if(!d.ok){
    $('adhocStatus').textContent = '❌ '+(d.error||'scan failed');
    if(d.log && d.log.length){ $('adhocResult').innerHTML = '<div class="log">'+escapeHtml(d.log.join(NL))+'</div>'; }
    return;
  }
  renderAdhoc(d);
}

function sentiBadge(s){
  const v = String(s||'neutral').toLowerCase();
  const map = {positive:['ok','▲ positive'], negative:['err','▼ negative'],
               neutral:['gray','● neutral'], bullish:['ok','▲ bullish'],
               bearish:['err','▼ bearish'], mixed:['gray','◆ mixed']};
  const [cls, label] = map[v] || map.neutral;
  return '<span class="badge '+cls+'">'+label+'</span>';
}

function renderAdhoc(d){
  const p = d.profile || {}, o = d.overall || {}, c = d.cost || {};
  const zh = (p.search_terms_zh || []).join(' / ');
  const en = (p.search_terms_en || []).join(' / ');
  let html = '';
  // ---- profile + overall sentiment ----
  html += '<div class="hint" style="margin-top:10px"><b>'+escapeHtml(d.ticker)+'</b> — '+
          escapeHtml(p.name_zh||'')+(p.name_en?' / '+escapeHtml(p.name_en):'')+
          '<br><b>Names searched:</b> '+escapeHtml(zh)+(en?'<br><b>EN:</b> '+escapeHtml(en):'')+
          '<br><span style="color:var(--muted)">Lookback '+escapeHtml(d.lookback_days)+' days · '+
          escapeHtml(String((d.articles||[]).length))+' article(s)'+
          ((c.duplicates_merged)?' ('+escapeHtml(String(c.duplicates_merged))+' same-event copies merged)':'')+
          ' · cost: '+
          escapeHtml(String(c.tavily_searches||0))+' Tavily search(es), '+
          escapeHtml(String(c.ai_calls||0))+' AI call(s) · nothing saved</span></div>';
  if(o.summary){
    html += '<div class="card" style="margin-top:10px;background:#12151c">'+
      '<div style="margin-bottom:6px">'+sentiBadge(o.sentiment)+
      (o.confidence!=null?' <span class="badge gray">confidence '+escapeHtml(String(o.confidence))+'/10</span>':'')+
      (o.counts?' <span class="badge gray">'+escapeHtml(String(o.counts.positive||0))+' pos / '+
        escapeHtml(String(o.counts.negative||0))+' neg / '+
        escapeHtml(String(o.counts.neutral||0))+' neu</span>':'')+'</div>'+
      '<div style="font-size:13px;line-height:1.5">'+escapeHtml(o.summary)+'</div>'+
      ((o.themes&&o.themes.length)?'<div class="hint">Themes: '+escapeHtml(o.themes.join(', '))+'</div>':'')+
      '</div>';
  }
  // ---- the articles ----
  const rows = d.articles || [];
  if(rows.length){
    let body = '';
    for(const a of rows){
      const imp = a.importance!=null ? '⭐'+escapeHtml(a.importance) : '—';
      const outlets = parseInt(a.sources_count, 10) || 1;
      const outletBadge = outlets>1
        ? ' <span class="badge" title="'+escapeHtml((a.also_seen||[]).join(' | '))+'">'+escapeHtml(outlets)+' outlets</span>' : '';
      const recycledBadge = a.recycled
        ? ' <span class="badge gray" title="The model flagged this as a recycled/older story already covered">recycled</span>' : '';
      const safeUrl = safeHref(a.url);
      body += '<tr'+(a.recycled?' style="opacity:.6"':'')+'><td>'+escapeHtml(a.date||'')+'</td>'+
        '<td>'+escapeHtml(a.source||'')+'</td>'+
        '<td>'+imp+'</td>'+
        '<td>'+sentiBadge(a.sentiment)+'</td>'+
        '<td>'+escapeHtml(a.category||'')+'</td>'+
        '<td>'+(safeUrl?'<a href="'+escapeHtml(safeUrl)+'" target="_blank" rel="noopener">'+escapeHtml(a.title_en||a.title)+'</a>':escapeHtml(a.title_en||a.title))+
        recycledBadge+outletBadge+
        (a.lang==='zh' && safeUrl ? ' <a class="btn-x" style="text-decoration:none" target="_blank" rel="noopener" title="Open through Google Translate" href="https://translate.google.com/translate?sl=auto&tl=en&u='+encodeURIComponent(safeUrl)+'">译</a>' : '')+
        (a.reason?'<div style="color:var(--muted);font-size:11px">'+escapeHtml(a.reason)+'</div>':'')+
        (a.impact?'<div style="color:var(--muted);font-size:11px">→ '+escapeHtml(a.impact)+'</div>':'')+
        '</td></tr>';
    }
    html += '<div class="tablewrap"><table><thead><tr><th>Date</th><th>Source</th><th>Imp</th><th>Sentiment</th><th>Cat</th><th>Article</th></tr></thead><tbody>'+body+'</tbody></table></div>';
  }
  $('adhocResult').innerHTML = html;
  $('adhocStatus').textContent = '✅ Done. Nothing was saved — this scan left no trace.';
}

async function loadLookup(){
  $('lookupStatus').textContent = 'Fetching company lookup from the server...';
  let d;
  try { d = await api('/api/lookup'); }
  catch(e){ $('lookupStatus').textContent = '❌ '+errText(e, 'could not fetch lookup'); throw e; }
  if(!d.ok){ $('lookupStatus').textContent = '❌ '+(d.error||'could not fetch lookup'); return; }
  $('lookupView').value = JSON.stringify(d.lookup || {}, null, 2);
  const n = Object.keys(d.lookup || {}).length;
  $('lookupStatus').textContent = n + ' company profile(s) on the server. New tickers get looked up + populated automatically on the next run.';
}

async function rediscover(){
  if(!confirm('Force a re-discovery of all tickers now? (~1-2 Tavily searches + 1 AI call per ticker; new subsidiaries will be alerted on Telegram)')) return;
  $('lookupStatus').textContent = '🔍 Re-discovering subsidiaries on the server...';
  let d;
  try { d = await api('/api/rediscover', {}); }
  catch(e){ $('lookupStatus').textContent = '❌ '+errText(e, 'failed'); return; }
  $('lookupStatus').textContent = d.ok ? '✅ Discovery done: '+d.output : '❌ '+(d.error||'failed');
  loadLookup().catch(()=>{});
}

async function loadCron(){
  $('cronStatus').textContent = 'Checking schedule...';
  let d;
  try { d = await api('/api/cron'); }
  catch(e){ $('cronStatus').innerHTML='<span class="dot red"></span><b>Schedule check failed:</b> '+escapeHtml(errText(e)); throw e; }
  const c = d.cron; const el = $('cronStatus');
  if(!c){ el.innerHTML='<span class="dot gray"></span><b>Could not reach server.</b>'; return; }
  const daemon = String(c.cron_daemon_active||'').trim();
  if(c.active === 'active'){
    el.innerHTML = '<span class="dot green"></span><b>Schedule armed (2x daily, Mon–Fri).</b> Runs at 00:00 ET (China morning) and 09:15 ET (15 min before the US open). Both are outside DeepSeek peak pricing; auto-adjusts for DST.<br><span style="color:var(--muted)">'+escapeHtml(c.cron_line||'')+'</span>';
  } else if(c.installed && daemon !== 'active'){
    // Jobs exist but cron cannot run them - say so instead of "not installed".
    el.innerHTML = '<span class="dot red"></span><b>Schedule installed but the cron daemon is '+escapeHtml(daemon||'not running')+'.</b> Fix on the server: <code>sudo systemctl enable --now cron</code><br><span style="color:var(--muted)">'+escapeHtml(c.cron_line||'')+'</span>';
  } else {
    el.innerHTML = '<span class="dot red"></span><b>Schedule not installed.</b> Upload config (Step 3) to install it. cron: '+escapeHtml(daemon||'unknown');
  }
}

async function runNow(withSnapshot){
  showMsg('Running the real updater on the server now...','ok');
  const onConfig = configTabVisible();
  const cfgBtn = onConfig ? $('uploadStatus') : null;
  const started = Date.now();
  if(cfgBtn) cfgBtn.textContent = '▶ Running the real updater on the server… (0s)';
  const tick = cfgBtn ? setInterval(() => {
    cfgBtn.textContent = '▶ Running the real updater on the server… ('
      + Math.round((Date.now() - started) / 1000) + 's)';
  }, 1000) : null;
  let d;
  try {
    d = await api('/api/run_now' + (withSnapshot ? '?snapshot=1' : ''), {snapshot: withSnapshot?1:0});
  } catch(e) {
    d = { ok:false, error:errText(e) };
  } finally {
    if(tick) clearInterval(tick);
  }
  writeLog(d.output || d.error || '');
  // Reflect what actually happened instead of a generic "test works" message.
  const out = d.output || '';
  const secs = Math.round((Date.now() - started) / 1000);
  let msg = '';
  if(out.includes('Digest sent') || out.includes('snapshot sent')) msg = '✅ Real run done - Telegram message sent.';
  else if(out.includes('No items to push') || out.includes('No new items') || out.includes('nothing to do') || out.includes('nothing sent')) msg = 'ℹ️ Run done - nothing NEW to send (dedup). ' + (withSnapshot ? 'No notable news in the last 24h.' : 'Try 📊 Run now + snapshot for the current picture.');
  else msg = d.ok ? '✅ Real run completed (see log).' : '❌ '+(d.error||'run failed');
  if(cfgBtn) cfgBtn.textContent = '▶ Run finished in ' + secs + 's — ' + msg.replace(/^[^0-9A-Za-z]*/, '');
  showMsg(msg, d.ok?'ok':'err');
  loadLogs().catch(()=>{}); }

// Status badge for a run-history row. Only a genuine failure is red:
//   ran         - completed
//   interrupted - the run stopped because its OUTPUT READER went away (closed
//                 window, killed pipe). Nothing in the pipeline failed.
//   disabled    - the updater is switched off in config
//   anything else (error, ...) - a real failure, red
function runBadge(status){
  const s = String(status||'?');
  if(s === 'ran')         return '<span class="badge ok">ran</span>';
  if(s === 'interrupted') return '<span class="badge warn">interrupted</span>';
  if(s === 'disabled')    return '<span class="badge gray">disabled</span>';
  return '<span class="badge err">'+escapeHtml(s)+'</span>';
}

async function loadLogs(){
  $('logStatus').textContent = 'Fetching run history...';
  let d;
  try { d = await api('/api/logs'); }
  catch(e){
    const msg = errText(e, 'could not fetch run history');
    $('logStatus').textContent = '❌ '+msg;
    $('logTableWrap').innerHTML = '<div class="empty">'+escapeHtml(msg)+'</div>';
    throw e;
  }
  const logs = d.logs || [];
  const wrap = $('logTableWrap');
  // "No runs yet" and "cannot reach the server" used to look identical.
  if(d.error){ $('logStatus').textContent = '❌ '+d.error; wrap.innerHTML='<div class="empty">'+escapeHtml(d.error)+'</div>'; return; }
  if(!logs.length){ $('logStatus').textContent='No runs recorded yet.'; wrap.innerHTML='<div class="empty">No run history yet.</div>'; return; }
  $('logStatus').textContent = logs.length + ' run(s) recorded.';
  let rows='';
  for(const r of logs.slice(0,10)){
    rows += '<tr><td>'+escapeHtml(r.timestamp||'—')+'</td><td>'+runBadge(r.status)+'</td>'+
      '<td>'+escapeHtml(r.tickers_checked||0)+'</td><td>'+escapeHtml(r.new_items||0)+'</td>'+
      '<td>'+escapeHtml(r.sent_items||0)+'</td><td>'+(r.duration_sec!=null?escapeHtml(r.duration_sec)+'s':'—')+'</td></tr>';
    // The reason, on its own line, for anything that did not simply "run".
    if(r.error){
      rows += '<tr class="detail"><td colspan="6">'+escapeHtml(r.error)+'</td></tr>';
    }
    // Per-source detail: "ran / 0 new" is otherwise indistinguishable from a
    // quiet day, so show what each source actually contributed and flag the ones
    // that have been silent for several runs.
    const stats = r.source_stats || {};
    const names = Object.keys(stats);
    if(names.length){
      const parts = names.map(n => n + ' ' + (stats[n].kept||0) + '/' + (stats[n].fetched||0) +
        (stats[n].failed ? ' (' + stats[n].failed + ' failed)' : ''));
      rows += '<tr class="detail"><td colspan="6" style="font-size:12px;color:#8b93a7">sources: '+
        escapeHtml(parts.join(' · '))+'</td></tr>';
    }
    for(const w of (r.source_warnings || [])){
      rows += '<tr class="detail"><td colspan="6" style="color:#f87171">⚠️ '+escapeHtml(w)+'</td></tr>';
    }
  }
  wrap.innerHTML = '<div class="tablewrap"><table><thead><tr><th>Time (ET)</th><th>Status</th><th>Tickers</th><th>New</th><th>Sent</th><th>Duration</th></tr></thead><tbody>'+rows+'</tbody></table></div>';
}

function escapeHtml(s){ return String(s).replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
// Escaping does not make a URL safe: `javascript:` contains no HTML-special
// character. Only http(s) may become a link (a feed can carry any scheme).
// indexOf, not a regex: this HTML lives in a Python string, where the escaped
// slashes a URL regex needs would be interpreted by Python first.
function safeHref(u){
  var s = String(u||'').trim(), low = s.toLowerCase();
  return (low.indexOf('http://') === 0 || low.indexOf('https://') === 0) ? s : '';
}

load().catch(function(e){
  // Without this, a failed /api/config left every pane hidden and nothing on
  // screen explaining why - and the next click could have overwritten the
  // config with the empty form. Show the error, reveal the tab, refuse uploads.
  window._configBroken = true;
  const b = $('uploadBtn');
  if (b){ b.disabled = true; b.title = 'Configuration could not be loaded'; }
  showMsg('Could not load the configuration: ' + (e && e.message ? e.message : e) +
    ' - Upload is disabled until this is fixed.', 'err');
  try { showTab('config'); } catch(_) {}
});
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass

    def _send_json(self, obj, status=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass   # the browser navigated away mid-response; not an error

    def _send_html(self, html):
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("X-Content-Type-Options", "nosniff")
        # The page is served from changing source (a code change must be visible
        # on reload, not after a cache expiry). A stale copy of an older panel
        # is indistinguishable from a broken one.
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _origin_ok(self):
        """
        Reject requests that did not come from the panel itself.

        Binding to 127.0.0.1 does NOT protect a local server from the browser:
        a page on evil.com can point its own hostname at 127.0.0.1
        (DNS rebinding), at which point it is same-origin and can both read
        /api/* and POST to it. So every request must present a loopback Host
        header, and any Origin/Referer that IS present must be the panel's own
        origin - same scheme, host AND port.

        The old check compared hostnames only and treated an unparsable value
        as "" (which was in the allow-list), so `Origin: null` - what a
        sandboxed iframe or a file:// page sends - passed, as did any other
        page on a loopback port. Both are refused now.
        """
        allowed_hosts = ("127.0.0.1", "localhost", "::1")
        our_port = int(getattr(self.server, "server_port", PORT) or PORT)

        raw_host = str(self.headers.get("Host") or "").strip()
        try:
            parsed_host = urlparse("http://" + raw_host)
            host = (parsed_host.hostname or "").lower()
            host_port = parsed_host.port
        except ValueError:
            host = ""
            host_port = None
        if host not in allowed_hosts or (host_port is not None and host_port != our_port):
            self._send_json({"ok": False, "error":
                             "Refused: this endpoint only answers requests addressed "
                             "to localhost."}, 403)
            return False

        def same_origin(value):
            """None = header absent; True/False = parsed verdict."""
            if value is None:
                return None
            text = str(value).strip()
            if not text or text.lower() == "null":
                return False
            try:
                parsed = urlparse(text)
            except Exception:
                return False
            if parsed.scheme not in ("http", "https"):
                return False
            hostname = (parsed.hostname or "").lower()
            try:
                port = parsed.port
            except ValueError:
                return False
            if port is None:
                port = 443 if parsed.scheme == "https" else 80
            return hostname in allowed_hosts and port == our_port

        for header in ("Origin", "Referer"):
            verdict = same_origin(self.headers.get(header))
            if verdict is False:
                self._send_json({"ok": False, "error":
                                 "Refused: cross-site request blocked."}, 403)
                return False
        return True

    def _read_json_body(self):
        """Read+parse a JSON object body, returning (dict, error_message)."""
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except (TypeError, ValueError):
            return None, "Bad Content-Length header."
        if length < 0 or length > 8 * 1024 * 1024:
            return None, "Request body missing or too large."
        try:
            raw = self.rfile.read(length).decode("utf-8") if length else ""
            parsed = json.loads(raw) if raw.strip() else {}
        except Exception as exc:
            return None, "Could not parse the request body as JSON (%s)." % exc
        if not isinstance(parsed, dict):
            return None, "Request body must be a JSON object."
        return parsed, None

    def do_GET(self):
        parsed = urlparse(self.path)
        if not self._origin_ok():
            return
        if parsed.path in POST_ONLY_API:
            # Mutating endpoints must not be reachable by a plain GET/<img>.
            self._send_json({"ok": False, "error":
                             "This endpoint requires POST."}, 405)
            return
        if parsed.path in ("/", "/index.html"):
            self._send_html(HTML)
        elif parsed.path == "/api/ping":
            # Cheap liveness/identity probe (no gcloud calls).
            self._send_json({"ok": True, "app": "portfolio-news-updater"})
        elif parsed.path == "/api/config":
            # NEVER return the real secrets. This endpoint is readable by any
            # page that can reach the panel (DNS rebinding makes 127.0.0.1
            # reachable from a remote origin), so the response only says WHICH
            # keys are set. The form shows them masked; /api/upload keeps a key
            # that the request omits or echoes back as the mask.
            secrets = load_secrets()
            masked = {}
            for key in SECRET_KEYS:
                value = str(secrets.get(key) or "")
                masked[key] = SECRET_MASK if value else ""
            # A config file that EXISTS but cannot be parsed is the dangerous
            # case: the panel would show every field blank and an Upload would
            # then write that emptiness back. Report it so the UI can refuse.
            cfg_now = load_config()
            read_errors = _current_read_errors()
            self._send_json({"config": cfg_now, "secrets": masked,
                             "secrets_masked": True,
                             "read_errors": read_errors,
                             # Single source of truth for the form's fallbacks.
                             "defaults": DEFAULT_CONFIG})
        elif parsed.path == "/api/status":
            self._send_json({
                "gcloud": gcloud_available(),
                "auth": auth_status(),
                "vm": vm_status(),
            })
        elif parsed.path == "/api/logs":
            logs, logs_error = fetch_vm_run_history()
            self._send_json({"ok": not logs_error, "logs": logs,
                             "error": logs_error})
        elif parsed.path == "/api/cron":
            self._send_json({"ok": True, "cron": fetch_vm_cron_status()})
        elif parsed.path == "/api/news":
            self._handle_news()
        elif parsed.path == "/api/effective_meta":
            self._handle_effective_meta()
        elif parsed.path == "/api/lookup":
            self._handle_lookup()
        elif parsed.path == "/api/tavily":
            self._handle_tavily_usage()
        else:
            self._send_json({"error": "not found"}, 404)

    def _handle_auth(self):
        """
        Start `gcloud auth login --no-launch-browser` and return the OAuth URL.

        Modern gcloud uses OAuth 2.0 PKCE with a per-process code_verifier held
        in memory and reads the verification code from stdin of THAT SAME
        process. Killing the process after capturing the URL destroys the PKCE
        session, so we keep the child alive in _AUTH_SESSION until
        /api/auth_code writes the code to its stdin (or a new login replaces it).
        """
        global _AUTH_SESSION
        gcloud = _find_gcloud()
        if not gcloud:
            self._send_json({"ok": False, "url": None, "authed": False,
                             "account": None,
                             "output": "gcloud not found. Install the Google Cloud CLI."})
            return
        with _AUTH_LOCK:
            old = _AUTH_SESSION
            _AUTH_SESSION = None
        if old and old.get("proc") is not None:
            _kill_process_tree(old["proc"])
        try:
            proc = subprocess.Popen(
                [gcloud, "auth", "login", "--no-launch-browser", "--brief"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                errors="replace", bufsize=1,
                start_new_session=(os.name != "nt"),
            )
        except OSError as exc:
            self._send_json({"ok": False, "url": None, "authed": False,
                             "account": None, "output": f"Could not run gcloud: {exc}"})
            return

        ready = threading.Event()
        session = {"proc": proc, "lines": [], "url": None, "thread": None}

        def _reader():
            try:
                for raw in proc.stdout:
                    line = raw.rstrip("\r\n")
                    session["lines"].append(line)
                    s = line.strip()
                    if (session["url"] is None and s.startswith("https://")
                            and ("accounts.google.com" in s or "oauth" in s.lower())):
                        session["url"] = s
                        ready.set()
            except Exception:
                pass
            finally:
                ready.set()

        t = threading.Thread(target=_reader, daemon=True)
        session["thread"] = t
        t.start()
        ready.wait(timeout=25)

        url = session["url"]
        text = "\n".join(session["lines"]).strip()
        if url and proc.poll() is None:
            with _AUTH_LOCK:
                _AUTH_SESSION = session
            try:
                webbrowser.open(url)
            except Exception:
                pass   # the URL is shown in the panel either way
        elif proc.poll() is None:
            # No OAuth URL after 25s -> abort the hung child so it does not leak.
            _kill_process_tree(proc)
            t.join(timeout=3)
            text = "\n".join(session["lines"]).strip()
        auto = auth_status()
        self._send_json({"ok": True, "url": url,
                         "authed": bool(auto.get("authed")),
                         "account": auto.get("account"),
                         "output": text[-800:]})

    def _handle_auth_code(self):
        """Finish `gcloud auth login` by feeding the code to the live PKCE process."""
        global _AUTH_SESSION
        data, error = self._read_json_body()
        if error:
            self._send_json({"ok": False, "error": error}, 400)
            return
        code = str((data or {}).get("code") or "").strip()
        if not code:
            self._send_json({"ok": False, "error": "No verification code given."}, 400)
            return
        if not re.fullmatch(r"[A-Za-z0-9_/+\-=]{4,256}", code):
            self._send_json({"ok": False, "error":
                             "That does not look like a verification code."}, 400)
            return
        with _AUTH_LOCK:
            session = _AUTH_SESSION
            _AUTH_SESSION = None
        proc = session.get("proc") if session else None
        if proc is None or proc.poll() is not None:
            self._send_json({"ok": False, "error":
                             "Login session expired or not started - click Authenticate "
                             "to Google again."}, 400)
            return
        ok = False
        err_msg = ""
        try:
            proc.stdin.write(code + "\n")
            proc.stdin.flush()
            proc.stdin.close()
            rc = proc.wait(timeout=60)
            ok = (rc == 0)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc)
            err_msg = "Timed out waiting for gcloud to verify the code."
        except Exception as exc:
            _kill_process_tree(proc)
            err_msg = f"Could not send code to gcloud: {exc}"
        if session.get("thread"):
            session["thread"].join(timeout=5)
        output = "\n".join(session.get("lines") or []).strip()
        status = auth_status()
        authed = bool(ok and status.get("authed"))
        self._send_json({"ok": authed,
                         "account": status.get("account"),
                         "error": "" if authed else (err_msg or output[-400:] or "Login failed."),
                         "output": output[-400:]})

    def _handle_create_vm(self):
        project = get_project()
        if not project:
            self._send_json({"ok": False, "error":
                             "No Google Cloud project found. First open "
                             "https://console.cloud.google.com once, accept the terms and "
                             "enable billing (the Always-Free tier stays free), then come "
                             "back here and click Authenticate again."})
            return
        # Fresh projects need the Compute Engine API enabled before any
        # 'gcloud compute' call works. Idempotent; ~10-30s on first use.
        # Surface a failure instead of leaving the user with a confusing
        # create error (e.g. billing not enabled).
        ok_api, out_api, err_api = run_gcloud(
            ["services", "enable", "compute.googleapis.com",
             "--project", project, "--quiet"], timeout=120)
        api_note = ""
        if not ok_api:
            api_note = (f"  [warn] Could not enable Compute Engine API: "
                        f"{(err_api or out_api).strip()[:200]}\n")
        existing = vm_status()
        if existing:
            ok, out, err = self._deploy_to_vm(project)
            self._send_json({"ok": ok, "error": (err or "") if not ok else "",
                             "output": (f"VM already exists (status: {existing}).\n" + out + err)})
            return
        ok, out, err = False, "", ""
        created_zone = None
        for zone in VM_ZONES:
            ok, out, err = run_gcloud([
                "compute", "instances", "create", VM_NAME,
                "--zone", zone, "--machine-type", VM_MACHINE,
                "--image-family", VM_IMAGE, "--image-project", "debian-cloud",
                "--boot-disk-size", "10GB", "--tags", "http-server", "--quiet",
            ], timeout=300)
            if ok:
                created_zone = zone
                break
            if "ZONE_RESOURCE_POOL_EXHAUSTED" not in err and "resource_availability" not in err:
                break
        if api_note:
            out = api_note + out
        if ok:
            ok2, out2, err2 = self._deploy_to_vm(project)
            ok = ok2; out += out2; err += err2
            if created_zone:
                out = f"(created in zone {created_zone})\n" + out
        self._send_json({"ok": ok, "error": ("" if ok else (err or out).strip()[-500:]),
                         "output": out + err})

    @staticmethod
    def _ssh_err(ok, out, err):
        if ok:
            return ""
        combined = (err or "").strip() or (out or "").strip()
        return combined[-500:] if combined else "Remote command failed."

    def _deploy_to_vm(self, project):
        zone = find_vm_zone()
        if not zone:
            return False, "", "VM not found."
        running, why = ensure_vm_running(zone)
        if not running:
            return False, "", why
        home = get_vm_home(zone)
        if not home:
            return False, "", "Could not determine the server's home directory over SSH (is the VM still booting?)."
        out, err = "", ""
        files = ["news_updater.py", "news_web.py", "requirements.txt", "setup_cloud.sh",
                 "config_local.json", "secrets_local.json"]
        for f in files:
            src = os.path.join(BASE_DIR, f)
            if os.path.exists(src):
                ok, o, e = run_gcloud([
                    "compute", "scp", "--zone", zone, src,
                    f"{VM_NAME}:{home}/", "--quiet"], timeout=180)
                out += o; err += e
                if not ok:
                    return False, out, (err + "\n" +
                                        "Upload failed while copying %s." % f)
        # This runs `apt-get update` + a pip install of edgartools + the cron
        # install, which on an e2-micro routinely exceeds 5 minutes; the old
        # 300s limit killed the LOCAL gcloud while the remote work continued,
        # so the retry then failed on a dpkg lock that looked unrelated.
        ok, o, e = run_gcloud([
            "compute", "ssh", "--zone", zone, VM_NAME,
            "--command", "cd ~ && chmod 600 secrets_local.json 2>/dev/null || true; bash setup_cloud.sh",
            "--quiet"], timeout=900)
        out += o; err += e
        return ok, out, err

    def _handle_run_now(self, snapshot=False):
        zone = find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        running, why = ensure_vm_running(zone)
        if not running:
            self._send_json({"ok": False, "error": why})
            return
        extra = " --snapshot" if snapshot else ""
        # A real run takes ~5-15 minutes on an e2-micro (the run history shows
        # up to ~18 min on busy days), so allow a generous margin instead of the
        # old 600s, which could cut a run off mid-flight.
        ok, out, err = run_gcloud([
            "compute", "ssh", "--zone", zone, VM_NAME,
            "--command", f"cd ~ && python3 news_updater.py --force{extra} 2>&1",
            "--quiet"], timeout=1800)
        self._send_json({"ok": ok, "error": self._ssh_err(ok, out, err), "output": out + err})

    def _handle_effective_meta(self):
        """
        The names + subsidiaries the updater ACTUALLY searches with, per ticker.

        The Step 3 textarea only ever held the user's own config, which is why
        it looked empty for HUIZ/YB/CAAS/LU while the app was in fact searching
        discovered entities for them. This returns the real (merged) view so the
        panel can seed the editor with everything, and the user can edit it in
        one place.
        """
        zone = find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        ok, out, err = run_gcloud([
            "compute", "ssh", "--zone", zone, VM_NAME,
            "--command", "cd ~ && python3 news_updater.py --dump-effective-meta "
                         "2>/dev/null || echo '{}'",
            # Read-only on the VM now (no discovery, no credits), so this is
            # fast; the old 90 s limit used to cut off a discovery run that kept
            # spending remotely after the panel gave up.
            "--quiet"], timeout=180)
        if not ok:
            self._send_json({"ok": False, "error": (err or "SSH failed").strip()[:300]})
            return
        try:
            data = json.loads(out)
        except Exception:
            self._send_json({"ok": False, "error": "Could not parse the effective metadata."})
            return
        self._send_json({"ok": True, "meta": data if isinstance(data, dict) else {}})

    def _handle_news(self):
        """Fetch the stored news DB from the VM via the updater's --dump-news mode."""
        zone = find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        ok, out, err = run_gcloud([
            "compute", "ssh", "--zone", zone, VM_NAME,
            "--command", "cd ~ && python3 news_updater.py --dump-news 2>/dev/null",
            "--quiet"], timeout=90)
        if not ok:
            self._send_json({"ok": False, "error": (err or "SSH failed").strip()[:400]})
            return
        try:
            data = json.loads(out)
            self._send_json({"ok": True, "news": data if isinstance(data, list) else []})
        except Exception:
            self._send_json({"ok": False, "error": "Could not parse stored news from the server."})

    def _handle_lookup(self):
        """Fetch the auto-grown company lookup from the VM (--dump-lookup)."""
        zone = find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        ok, out, err = run_gcloud([
            "compute", "ssh", "--zone", zone, VM_NAME,
            "--command", "cd ~ && python3 news_updater.py --dump-lookup 2>/dev/null || echo '{}'",
            "--quiet"], timeout=90)
        if not ok:
            self._send_json({"ok": False, "error": (err or "SSH failed").strip()[:400]})
            return
        try:
            data = json.loads(out)
            self._send_json({"ok": True, "lookup": data if isinstance(data, dict) else {}})
        except Exception:
            self._send_json({"ok": False, "error": "Could not parse company lookup from the server."})

    def _handle_tavily_usage(self):
        """Fetch the Tavily + EXA usage trackers from the VM (--dump-usage)."""
        zone = find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        ok, out, err = run_gcloud([
            "compute", "ssh", "--zone", zone, VM_NAME,
            "--command", "cd ~ && python3 news_updater.py --dump-usage 2>/dev/null || echo '{}'",
            "--quiet"], timeout=60)
        if not ok:
            self._send_json({"ok": False, "error": (err or "SSH failed").strip()[:400]})
            return
        try:
            data = json.loads(out)
            if "tavily" in data and "exa" in data:
                data.setdefault("deepseek", {})
                self._send_json({"ok": True, "usage": data})
            else:
                # Old layout (single dict) -> wrap it
                self._send_json({"ok": True, "usage": {"tavily": data, "exa": {},
                                                       "deepseek": {}}})
        except Exception:
            self._send_json({"ok": False, "error": "Could not parse usage from the server."})

    def _handle_rediscover(self):
        """Force a full company re-discovery on the VM (--rediscover)."""
        zone = find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        ok, out, err = run_gcloud([
            "compute", "ssh", "--zone", zone, VM_NAME,
            "--command", "cd ~ && python3 news_updater.py --rediscover 2>&1",
            "--quiet"], timeout=600)
        tail = (out + err).strip().splitlines()
        tail = tail[-15:] if len(tail) > 15 else tail
        self._send_json({"ok": ok, "error": self._ssh_err(ok, out, err),
                         "output": "\n".join(tail)})

    def _handle_purge_junk(self):
        """Delete stored junk (never-pushed, importance<=2) on the VM."""
        zone = find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        ok, out, err = run_gcloud([
            "compute", "ssh", "--zone", zone, VM_NAME,
            "--command", "cd ~ && python3 news_updater.py --purge-junk 2>&1",
            "--quiet"], timeout=120)
        tail = (out + err).strip().splitlines()
        tail = tail[-10:] if len(tail) > 10 else tail
        self._send_json({"ok": ok, "error": self._ssh_err(ok, out, err),
                         "output": "\n".join(tail)})

    def _handle_purge_duplicates(self):
        """Delete same-story duplicates from the stored news on the VM.

        The panel calls this twice: dry=true to size the job and show the user
        what would go, then dry=false after they confirm. A purge can remove a
        large share of the archive, so it is never run unseen.
        """
        zone = find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        data, error = self._read_json_body()
        if error:
            self._send_json({"ok": False, "error": error}, 400)
            return
        dry = bool((data or {}).get("dry"))
        flag = ("--dry-run --purge-duplicates" if dry else "--purge-duplicates")
        ok, out, err = run_gcloud([
            "compute", "ssh", "--zone", zone, VM_NAME,
            "--command", f"cd ~ && python3 news_updater.py {flag} 2>&1",
            "--quiet"], timeout=180)
        tail = (out + err).strip().splitlines()
        tail = tail[-24:] if len(tail) > 24 else tail
        self._send_json({"ok": ok, "error": self._ssh_err(ok, out, err),
                         "dry": dry, "output": "\n".join(tail)})

    def _handle_regroup_events(self):
        """AI-group the stored rows into events and keep one row per event.

        Same two-step contract as the duplicate purge: dry=true prints the plan
        (and is free to re-run), dry=false applies it.
        """
        zone = find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        data, error = self._read_json_body()
        if error:
            self._send_json({"ok": False, "error": error}, 400)
            return
        dry = bool((data or {}).get("dry"))
        flag = ("--dry-run --regroup-events" if dry else "--regroup-events")
        ok, out, err = run_gcloud([
            "compute", "ssh", "--zone", zone, VM_NAME,
            "--command", f"cd ~ && python3 news_updater.py {flag} 2>&1",
            "--quiet"], timeout=600)
        tail = (out + err).strip().splitlines()
        tail = tail[-30:] if len(tail) > 30 else tail
        self._send_json({"ok": ok, "error": self._ssh_err(ok, out, err),
                         "dry": dry, "output": "\n".join(tail)})

    def _handle_delete_news(self):
        """
        Delete ONE stored news row on the VM (the panel's per-row ✕ button).

        Identified by (ticker, source, item_hash) exactly as --dump-news
        returned them. Every field is sanitized before it reaches the SSH
        command - this is user-supplied input going into a shell string.
        """
        zone = find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        payload, error = self._read_json_body()
        if error:
            self._send_json({"ok": False, "error": error}, 400)
            return

        def clean(value, allowed, maxlen):
            return "".join(ch for ch in str(value or "") if ch in allowed)[:maxlen]

        # Allow '~' so '<TICKER>~SECTOR' sector-watch rows can be deleted too.
        ticker = clean(payload.get("ticker"), set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-~"), 24)
        source = clean(payload.get("source"),
                       set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_"), 24)
        item_hash = clean(payload.get("item_hash"), set("0123456789abcdef"), 64)
        pushed = bool(payload.get("pushed"))
        if not ticker or not item_hash:
            self._send_json({"ok": False, "error": "Missing ticker or item hash."})
            return
        mode = "--delete-news-pushed" if pushed else "--delete-news"
        arg = f"{ticker}|{source}|{item_hash}"
        ok, out, err = run_gcloud([
            "compute", "ssh", "--zone", zone, VM_NAME,
            "--command", f"cd ~ && python3 news_updater.py {mode}='{arg}' 2>&1",
            "--quiet"], timeout=120)
        text = (out + err).strip()
        deleted = 0
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    deleted = json.loads(line).get("deleted", 0)
                    break
                except Exception:
                    continue
        self._send_json({"ok": ok and deleted > 0, "deleted": deleted,
                         "error": "" if deleted else (text or "nothing deleted"),
                         "output": text})

    def _handle_adhoc_scan(self):
        """
        One-off deep search for ANY ticker (panel "Deep search" tab).

        Runs the updater's `--adhoc-scan` mode on the VM, which is a READ-ONLY
        path: it resolves the company's brands with discovery, deep-searches the
        lookback window, scores + labels each article and summarises the overall
        sentiment - without writing news.db, company_lookup.json, the dedup
        ledger, the usage counters or Telegram. Nothing about the scan is
        persisted on this side either: the result goes straight to the browser.
        """
        zone = find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        data, error = self._read_json_body()
        if error:
            self._send_json({"ok": False, "error": error}, 400)
            return
        # Sanitize: this value reaches a shell command line.
        ticker = "".join(ch for ch in str((data or {}).get("ticker") or "")
                         if ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.-")[:12].upper()
        try:
            days = max(7, min(365, int((data or {}).get("days", 75))))
        except (TypeError, ValueError):
            days = 75
        if not ticker:
            self._send_json({"ok": False, "error": "No ticker given."}, 400)
            return
        running, why = ensure_vm_running(zone)
        if not running:
            self._send_json({"ok": False, "error": why})
            return
        # A scan is discovery + several searches + 2 AI calls: allow real margin.
        ok, out, err = run_gcloud([
            "compute", "ssh", "--zone", zone, VM_NAME,
            "--command", f"cd ~ && python3 news_updater.py "
                         f"--adhoc-scan={ticker}:{days} 2>&1",
            "--quiet"], timeout=900)
        text = (out + err).strip()
        result = None
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    result = json.loads(line)
                    break
                except Exception:
                    continue
        if result is None:
            self._send_json({"ok": False,
                             "error": "The scan produced no result.",
                             "log": text.splitlines()[-20:]})
            return
        self._send_json(result)

    def _handle_translate(self):
        """
        Translate a few headline strings with the user's own AI key.

        Runs the updater's --translate-texts mode on the VM, so the API key
        never leaves the server and the panel needs no translation service of
        its own. Text is streamed over SSH stdin into a per-call mktemp file
        (cleaned up on exit), avoiding both concurrent-click races and Windows
        command-line length limits.
        """
        zone = find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        data, error = self._read_json_body()
        if error:
            self._send_json({"ok": False, "error": error}, 400)
            return
        texts = [str(t)[:500] for t in (data or {}).get("texts", []) if str(t).strip()][:20]
        if not texts:
            self._send_json({"ok": False, "error": "No text given."}, 400)
            return
        running, why = ensure_vm_running(zone)
        if not running:
            self._send_json({"ok": False, "error": why})
            return
        payload = json.dumps({"texts": texts}, ensure_ascii=False)
        cmd = ("cd ~ && tmp=$(mktemp /tmp/nu_texts.XXXXXX.json) && "
               "trap 'rm -f \"$tmp\"' EXIT && cat > \"$tmp\" && "
               "python3 news_updater.py --translate-texts=\"$tmp\" 2>&1")
        ok, out, err = run_gcloud([
            "compute", "ssh", "--zone", zone, VM_NAME, "--command", cmd,
            "--quiet"], timeout=180, input_text=payload)
        translations = []
        for line in reversed((out + err).splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    translations = json.loads(line).get("translations", [])
                    break
                except Exception:
                    continue
        self._send_json({"ok": bool(translations), "translations": translations,
                         "error": "" if translations else ((err or out).strip()[-300:])})

    def _handle_translate_stored(self):
        """Backfill English titles for stored rows that never got one."""
        zone = find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        data, _ = self._read_json_body()
        try:
            limit = max(1, min(400, int((data or {}).get("limit", 150))))
        except (TypeError, ValueError):
            limit = 150
        running, why = ensure_vm_running(zone)
        if not running:
            self._send_json({"ok": False, "error": why})
            return
        ok, out, err = run_gcloud([
            "compute", "ssh", "--zone", zone, VM_NAME,
            "--command", f"cd ~ && python3 news_updater.py --translate={limit} 2>&1",
            "--quiet"], timeout=600)
        result = {}
        for line in reversed((out + err).splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    result = json.loads(line)
                    break
                except Exception:
                    continue
        self._send_json({"ok": bool(result.get("ok")),
                         "translated": result.get("translated", 0),
                         "considered": result.get("considered", 0),
                         "error": "" if result.get("ok") else ((err or out).strip()[-300:])})

    def do_POST(self):
        parsed = urlparse(self.path)
        if not self._origin_ok():
            return
        # Mutating routes require application/json so cross-site simple HTML
        # forms (application/x-www-form-urlencoded / text/plain) are refused.
        ctype = str(self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send_json({"ok": False, "error":
                             "Refused: Content-Type must be application/json."}, 415)
            return
        if parsed.path == "/api/adhoc_scan":
            self._handle_adhoc_scan()
            return
        if parsed.path == "/api/translate":
            self._handle_translate()
            return
        if parsed.path == "/api/translate_stored":
            self._handle_translate_stored()
            return
        if parsed.path == "/api/run_now":
            self._handle_run_now(snapshot="snapshot=1" in parsed.query)
            return
        if parsed.path == "/api/create_vm":
            self._handle_create_vm()
            return
        if parsed.path == "/api/purge_junk":
            self._handle_purge_junk()
            return
        elif parsed.path == "/api/purge_duplicates":
            self._handle_purge_duplicates()
            return
        elif parsed.path == "/api/regroup_events":
            self._handle_regroup_events()
            return
        if parsed.path == "/api/rediscover":
            self._handle_rediscover()
            return
        if parsed.path == "/api/auth":
            self._handle_auth()
            return
        if parsed.path == "/api/auth_code":
            self._handle_auth_code()
            return
        if parsed.path == "/api/delete_news":
            self._handle_delete_news()
            return
        if parsed.path == "/api/upload":
            data, error = self._read_json_body()
            if error:
                self._send_json({"ok": False, "error": error}, 400)
                return
            # One upload at a time: the read-modify-write below must not
            # interleave with a second click, and the deploy that follows is
            # heavy (scp + ssh) so a duplicate is almost certainly accidental.
            if not CONFIG_LOCK.acquire(blocking=False):
                self._send_json({"ok": False, "error":
                                 "Another upload is already running - wait for it "
                                 "to finish."}, 409)
                return
            try:
                self._handle_upload(data)
            finally:
                CONFIG_LOCK.release()
            return
        self._send_json({"error": "not found"}, 404)

    def _handle_upload(self, data):
            cfg = load_config(); secrets = load_secrets()
            read_errors = _current_read_errors()
            if read_errors:
                bad = ", ".join(sorted(read_errors))
                self._send_json({"ok": False, "error":
                                 f"Refusing to overwrite {bad} because it could not be read "
                                 f"({next(iter(read_errors.values()))}). Fix the JSON file first."},
                                409)
                return
            # Sanitize tickers (A-Z 0-9 . -) - also blocks HTML/JS injection.
            cfg["tickers"] = [
                ''.join(c for c in t.strip().upper() if c.isascii() and (c.isalnum() or c in '.-'))
                for t in data.get("tickers", []) if t.strip()
            ]
            # Refuse an EMPTY watchlist. An empty list is almost always a failed
            # config load or a half-filled form, and saving it would wipe the
            # watchlist on this PC AND on the VM. Switching the updater off is a
            # switch, not an empty watchlist.
            deduped = []
            for t in cfg["tickers"]:
                if t and t not in deduped:
                    deduped.append(t)
            if not deduped:
                self._send_json({"ok": False, "error":
                                 "Refusing to save an empty watchlist. Add at least "
                                 "one ticker (or switch the updater off instead)."},
                                400)
                return
            cfg["tickers"] = deduped
            cfg["enabled"] = bool(data.get("enabled", True))
            # Only update keys the panel actually sends - this preserves any
            # hand-tuned values (initial_lookback_hours, max_items_per_run,
            # seen_retention_days, lookup_refresh_days, ...) instead of
            # silently resetting them on every upload.
            for key, lo, hi in (
                ("initial_lookback_hours", 1, 720),
                ("max_items_per_run", 1, 500),
                ("max_digest_items", 1, 100),
                ("lookup_refresh_days", 1, 365),
            ):
                if key in data and data[key] is not None:
                    try:
                        cfg[key] = max(lo, min(hi, int(data[key])))
                    except (TypeError, ValueError):
                        pass
            cfg["ai_provider"] = data.get("ai_provider", cfg.get("ai_provider", "deepseek"))
            cfg["ai_model"] = data.get("ai_model", cfg.get("ai_model", "deepseek-v4-flash"))
            cfg["ai_base_url"] = data.get("ai_base_url", cfg.get("ai_base_url", "https://api.deepseek.com"))
            # Ticker metadata follows the watchlist: entries for removed tickers
            # are dropped here (they used to be re-seeded into company_lookup.json
            # on every run and could claim brand names belonging to the new set).
            posted_meta = data.get("ticker_meta")
            if isinstance(posted_meta, dict):
                by_upper = {str(k).strip().upper(): v
                            for k, v in posted_meta.items() if isinstance(v, dict)}
                cfg["ticker_meta"] = {t: by_upper[t] for t in deduped if t in by_upper}
            else:
                old_meta = {str(k).strip().upper(): v
                            for k, v in (cfg.get("ticker_meta") or {}).items()}
                cfg["ticker_meta"] = {t: old_meta[t] for t in deduped if t in old_meta}
            feeds = cfg.get("rss_feeds") or {}
            by_upper_feeds = {str(k).strip().upper(): v for k, v in feeds.items()}
            cfg["rss_feeds"] = {t: by_upper_feeds[t] for t in deduped
                                if t in by_upper_feeds}
            # The hosted page's email allowlist (see firestore.rules). Only
            # applied when the browser sends the field.
            if "web_allowed_emails" in data:
                raw = data.get("web_allowed_emails")
                if isinstance(raw, str):
                    raw = re.split(r"[,\s;]+", raw)
                emails = []
                for e in (raw or []):
                    e = str(e).strip().lower()
                    if (e and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e)
                            and e not in emails):
                        emails.append(e)
                cfg["web_allowed_emails"] = emails
            cfg["push_mode"] = data.get("push_mode", cfg.get("push_mode", "all"))
            for key, lo, hi in (
                ("push_min_score", 1, 10),
                ("push_min_importance", 1, 10),
                ("push_max_per_ticker", 1, 20),
                ("news_retention_days", 1, 365),
                ("tavily_max_daily_searches", 0, 1000),
                ("tavily_max_monthly_searches", 0, 30000),
                ("tavily_min_free_items", 0, 50),
                ("deepseek_max_daily_searches", 0, 2000),
                ("deepseek_max_monthly_searches", 0, 60000),
            ):
                if key in data and data[key] is not None:
                    try:
                        cfg[key] = max(lo, min(hi, int(data[key])))
                    except (TypeError, ValueError):
                        pass
            # Keep seen_retention_days >= news_retention_days so re-fetched
            # articles aren't forgotten while still visible in the archive.
            news_ret = int(cfg.get("news_retention_days") or 21)
            if "seen_retention_days" in data and data["seen_retention_days"] is not None:
                try:
                    cfg["seen_retention_days"] = max(news_ret, min(730, int(data["seen_retention_days"])))
                except (TypeError, ValueError):
                    cfg["seen_retention_days"] = max(news_ret, int(cfg.get("seen_retention_days") or news_ret))
            else:
                cfg["seen_retention_days"] = max(news_ret, int(cfg.get("seen_retention_days") or news_ret))
            # Strings, so they need their own handling rather than the int loop.
            # An absent key keeps the existing value; an empty one clears it.
            if "web_url" in data:
                wurl = str(data.get("web_url") or "").strip()
                if wurl and not re.match(r"^https?://", wurl, re.IGNORECASE):
                    self._send_json({"ok": False, "error":
                                     "web_url must start with http:// or https:// (or be empty)."},
                                    400)
                    return
                cfg["web_url"] = wurl
                write_web_url_file(cfg["web_url"])
            # Secrets: ONLY overwrite a key the request actually carries.
            # `data.get(key, "")` used to erase any field the browser did not
            # send - and since the panel fills these inputs from /api/config, a
            # single failed config load left them empty and one "Upload config"
            # click wiped the Telegram token and all three API keys, locally and
            # on the VM. An empty string still means "clear this key" (the user
            # deliberately emptied the box), but a MISSING key means "keep it".
            # The mask sentinel means "the field still shows the saved value".
            for key in SECRET_KEYS:
                if key not in data:
                    continue                      # omitted -> keep stored value
                value = str(data[key] or "").strip()
                if value == SECRET_MASK:
                    continue                      # untouched masked field
                secrets[key] = value
            save_config(cfg); save_secrets(secrets)
            project = get_project()
            if not project:
                self._send_json({"ok": False, "saved_locally": True, "error":
                                 "Config saved on this PC, but no Google Cloud project was "
                                 "found so nothing was uploaded. First open "
                                 "https://console.cloud.google.com once, accept the terms and "
                                 "enable billing (the Always-Free tier stays free), then click "
                                 "Authenticate again."})
                return
            ok, out, err = self._deploy_to_vm(project)
            # Make the two states explicit: local config is written BEFORE the
            # deploy, so a failed upload must not read as a total failure (the
            # user's edits were in fact saved).
            msg = err or ("" if ok else out)
            if not ok:
                msg = ("Config saved on this PC, but uploading to the server FAILED "
                       "(some files may have been partially copied; re-upload once the "
                       "server is reachable).\n\n" + msg)
            self._send_json({"ok": ok, "saved_locally": True, "error": msg,
                             "output": out + err})


def main():
    if not gcloud_available():
        print("=" * 50)
        print(" gcloud is not installed.")
        print(" Install it: https://cloud.google.com/sdk/docs/install")
        print("=" * 50)
        return
    # Bind only to loopback so the panel is not reachable from other machines.
    # (Note: loopback alone does NOT stop a browser from reaching it - see
    # _origin_ok, which validates Host/Origin on every request.)
    HOST = "127.0.0.1"
    server = None
    port = PORT

    def panel_already_running(p):
        """
        Is a PortfolioNewsUpdater panel already answering on this port?

        Uses /api/ping, deliberately: /api/status shells out to gcloud several
        times (find_vm_zone, vm_status, auth_status) and can take many seconds,
        so it is useless as a liveness probe. /api/ping answers immediately and
        identifies the app.
        """
        try:
            # Bypass HTTP_PROXY/HTTPS_PROXY so loopback probes never route via a corporate proxy.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"http://127.0.0.1:{p}/api/ping", timeout=3) as resp:
                return b"portfolio-news-updater" in resp.read(200)
        except Exception:
            return False

    def write_panel_url(u):
        try:
            with open(os.path.join(BASE_DIR, PANEL_URL_FILE), "w",
                      encoding="utf-8") as f:
                f.write(u)
        except OSError:
            pass

    # Probe FIRST. The old code only looked for an existing panel after a bind
    # failed, so a panel running on 8002 while 8001 was free started a SECOND
    # panel - the exact two-instances problem the check was meant to prevent -
    # and the launcher's helper was left with no panel_url.txt to open.
    for candidate in (PORT, 8002, 8003):
        if panel_already_running(candidate):
            url = f"http://localhost:{candidate}"
            write_panel_url(url)
            print("=" * 56)
            print(f" A panel is ALREADY running: {url}")
            print(" Reusing it (no second panel was started).")
            print("=" * 56)
            return

    for candidate in (PORT, 8002, 8003):
        try:
            server = ThreadingHTTPServer((HOST, candidate), Handler)
            port = candidate
            break
        except OSError as exc:
            if panel_already_running(candidate):
                # Refusing to start a second copy is deliberate: two panels
                # serve DIFFERENT urls, so the browser could be showing an older
                # instance while edits go to the newer one - which looks exactly
                # like "the buttons stopped working". This bit me once already.
                url = f"http://localhost:{candidate}"
                write_panel_url(url)
                print("=" * 56)
                print(f" A panel is ALREADY running on {url}")
                print(" Nothing was started, to avoid two panels fighting.")
                print(" Close the existing panel window (or: taskkill /F /IM python.exe)")
                print(" and run start_cloud.bat again.")
                print("=" * 56)
                return
            print(f"  port {candidate} unavailable ({exc}); trying the next one...")
    if server is None:
        print("=" * 50)
        print(" Could not start: ports 8001-8003 are all in use.")
        print(" Close whatever is using them and run this again.")
        print("=" * 50)
        return
    if port != PORT:
        print(f"  NOTE: using port {port} instead of {PORT}.")
    url = f"http://localhost:{port}"
    # Record the REAL url so start_cloud.bat opens this panel and not whatever
    # else happens to be listening on the default port.
    write_panel_url(url)
    print(f"PortfolioNewsUpdater panel: {url}")
    # Keep the news-page link easy to find: write it beside panel_url.txt at
    # every start, so it survives even if the config is edited by hand.
    try:
        web = str(load_config().get("web_url") or "").strip()
        if web:
            write_web_url_file(web)
            print(f"News web app: {web}   (also in {WEB_URL_FILE})")
        else:
            print("No news-page link set yet - add \"web_url\" to config_local.json.")
    except Exception:
        pass
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
