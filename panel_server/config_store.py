"""Configuration, secrets, and panel HTML asset loading for the local control panel."""
from __future__ import annotations

import json
import os
import tempfile
import threading
from typing import Any

BASE_DIR: str = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE: str = os.path.join(BASE_DIR, "config_local.json")
SECRETS_FILE: str = os.path.join(BASE_DIR, "secrets_local.json")
PORT: int = 8001
# Written at startup with the URL the panel actually bound to, so the launcher
# opens THIS panel rather than whatever else is listening on the default port.
PANEL_URL_FILE: str = "panel_url.txt"
# The hosted news page's address, as its own one-line file: the link is easy to
# lose inside the ~40-key config, and this is what open_web.cmd reads.
WEB_URL_FILE: str = "web_url.txt"

# VM defaults (reuse the same free VM as the price monitor)
VM_NAME: str = "stock-monitor"
VM_MACHINE: str = "e2-micro"
VM_IMAGE: str = "debian-12"
VM_ZONES: list[str] = [
    "us-east1-b", "us-east1-c", "us-east1-d",
    "us-central1-a", "us-central1-b", "us-central1-c",
    "us-west1-a", "us-west1-b",
    "us-east4-a", "us-east4-b",
]

DEFAULT_CONFIG: dict[str, Any] = {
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
    "push_mode": "all",
    "push_min_score": 7,
    "push_min_importance": 5,
    "push_max_per_ticker": 2,
    # Quiet-run heartbeat settings (hand-edit config_local.json; see GUIDE-NEWS.md).
    "heartbeat_after_quiet_runs": 2,
    "heartbeat_reminder_every": 4,
    "web_url": "",
    "web_allowed_emails": [],
    "push_max_age_hours": 72,
    "event_repeat_window_days": 7,
    "sector_watch": False,
    "sector_watch_max_per_run": 2,
    "global_markets": False,
    "global_markets_max_per_run": 2,
    "tavily_max_daily_searches": 30,
    "tavily_max_monthly_searches": 900,
    "tavily_min_free_items": 4,
    "lookup_refresh_days": 30,
    "macro_enabled": True,
    "macro_max_per_run": 3,
    "macro_translate": True,
    "macro_keywords": [],
    "exa_max_daily_searches": 32,
    "exa_max_monthly_searches": 980,
    "exa_min_free_items": 6,
    "deepseek_max_daily_searches": 100,
    "deepseek_max_monthly_searches": 2000,
    "sources": {
        "sec": True,
        "hkex": True,
        "yahoo_finance": True,
        "seeking_alpha": True,
        "substack": True,
        "google_news_zh": True,
        "google_news_site": True,
        "google_news_macro": True,
        "eastmoney": True,
        "guba": True,
        "eastmoney_724": True,
        "sina_724": True,
        "exa": True,
        "exa_macro": True,
        "deepseek_search": True,
        "deepseek_macro": True,
        "deepseek_corp": True,
        "deepseek_hk": True,
        "deepseek_press": True,
        "regulators": True,
        "sector_regulation": True,
        "baidu": False,
        "tavily": True,
        "google_news_en": True,
    },
    "macro_triage_pool_max": 60,
    "ticker_meta": {},
    "rss_feeds": {},
    "substack_feeds": [],
}

DEFAULT_SECRETS: dict[str, str] = {
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "ai_api_key": "",
    "tavily_api_key": "",
    "exa_api_key": "",
    "deepseek_api_key": "",
}

# The secret fields the panel round-trips. Placeholder sent to the browser
# instead of the real value; if an upload echoes it back, the stored key is kept.
SECRET_KEYS: tuple[str, ...] = tuple(DEFAULT_SECRETS.keys())
SECRET_MASK: str = "__KEEP__"

# Endpoints that CHANGE something or trigger remote actions. All are POST-only
# with JSON Content-Type and Origin checks so a foreign page cannot trigger them
# via <img src="..."> or a cross-site HTML form.
POST_ONLY_API: tuple[str, ...] = (
    "/api/upload", "/api/delete_news", "/api/auth_code",
    "/api/auth", "/api/create_vm", "/api/run_now", "/api/purge_junk",
    "/api/purge_duplicates", "/api/regroup_events", "/api/rediscover",
    "/api/adhoc_scan", "/api/translate", "/api/translate_stored",
)
MUTATING_API: tuple[str, ...] = POST_ONLY_API

_READ_ERRORS: dict[str, str] = {}
_READ_ERR_LOCK = threading.Lock()
# Serialises read-modify-write of config/secrets. ThreadingHTTPServer serves
# each request in its own thread, so two Upload clicks could interleave.
CONFIG_LOCK = threading.Lock()


def _read_json(path: str, default: Any) -> Any:
    """
    Read one JSON file, tolerating a UTF-8 BOM and NEVER failing silently.

    Errors are recorded in `_READ_ERRORS` so `/api/config` can warn the UI and
    `/api/upload` can refuse to overwrite an unreadable file.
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


def _current_read_errors() -> dict[str, str]:
    with _READ_ERR_LOCK:
        return {
            os.path.basename(p): msg
            for p, msg in _READ_ERRORS.items()
            if p in (CONFIG_FILE, SECRETS_FILE)
        }


def _write_json(path: str, data: Any) -> None:
    """Atomic write: unique temp file in the SAME directory, then os.replace."""
    tmp: str | None = None
    try:
        fd, tmp = tempfile.mkstemp(
            dir=os.path.dirname(os.path.abspath(path)) or ".",
            prefix=os.path.basename(path) + ".",
            suffix=".tmp",
        )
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


def load_config() -> dict[str, Any]:
    cfg = _read_json(CONFIG_FILE, dict(DEFAULT_CONFIG))
    merged = dict(DEFAULT_CONFIG)
    merged.update(cfg or {})
    return merged


def load_secrets() -> dict[str, str]:
    sec = _read_json(SECRETS_FILE, dict(DEFAULT_SECRETS))
    merged = dict(DEFAULT_SECRETS)
    merged.update(sec or {})
    return merged


def save_config(cfg: dict[str, Any]) -> None:
    _write_json(CONFIG_FILE, cfg)


def save_secrets(sec: dict[str, str]) -> None:
    _write_json(SECRETS_FILE, sec)


def write_web_url_file(url: str, base_dir: str | None = None) -> bool:
    """Mirror the news-page link into web_url.txt (one line)."""
    path = os.path.join(base_dir or BASE_DIR, WEB_URL_FILE)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(str(url or "").strip())
        return True
    except OSError:
        return False


def load_panel_html(base_dir: str | None = None) -> str:
    """Assemble the control panel HTML from panel/{index.html,panel.css,panel.js}."""
    panel_dir = os.path.join(base_dir or BASE_DIR, "panel")
    with open(os.path.join(panel_dir, "index.html"), "r", encoding="utf-8") as fh:
        tmpl = fh.read()
    with open(os.path.join(panel_dir, "panel.css"), "r", encoding="utf-8") as fh:
        css = fh.read().rstrip("\n")
    with open(os.path.join(panel_dir, "panel.js"), "r", encoding="utf-8") as fh:
        js = fh.read().rstrip("\n")
    return tmpl.replace("/*__PANEL_CSS__*/", css).replace("/*__PANEL_JS__*/", js)


HTML: str = load_panel_html()
