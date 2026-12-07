"""Runtime state, file paths, and atomic JSON configuration helpers.

All mutable process-wide globals live in this module so every submodule in
``pnu`` reads the live value via ``state.<NAME>`` and test monkey-patches on
the ``news_updater`` facade propagate immediately.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime
from typing import Any

# edgartools - SEC EDGAR access. If it's missing, RSS + AI still work.
try:
    from edgar import Company, set_identity
    SEC_AVAILABLE = True
except Exception:
    Company = None
    set_identity = None
    SEC_AVAILABLE = False

# Package lives in <repo>/pnu/state.py, so BASE_DIR is the repo root.
BASE_DIR: str = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE: str = os.path.join(BASE_DIR, "config_local.json")
SECRETS_FILE: str = os.path.join(BASE_DIR, "secrets_local.json")
DB_FILE: str = os.path.join(BASE_DIR, "news.db")
# --db=PATH: run against a different database file. Combined with
# --lookback-hours this simulates a window ("what would the reader have been
# sent over the last N hours") on a COPY, so the live database, its `seen`
# ledger and its repeat state are never disturbed.
for _dbarg in sys.argv:
    if _dbarg.startswith("--db="):
        _dbval = _dbarg.split("=", 1)[1].strip()
        if _dbval:
            DB_FILE = os.path.abspath(_dbval)
        break
del _dbarg
if "_dbval" in globals():
    del _dbval

RUN_HISTORY_FILE: str = os.path.join(BASE_DIR, "news_run_history.json")
TAVILY_USAGE_FILE: str = os.path.join(BASE_DIR, "tavily_usage.json")
EXA_USAGE_FILE: str = os.path.join(BASE_DIR, "exa_usage.json")
DEEPSEEK_USAGE_FILE: str = os.path.join(BASE_DIR, "deepseek_usage.json")
COMPANY_LOOKUP_FILE: str = os.path.join(BASE_DIR, "company_lookup.json")
SEC_VALIDATE_FILE: str = os.path.join(BASE_DIR, "sec_validate.json")
# Exclusive-run marker (flock); see acquire_run_lock().
RUN_LOCK_FILE: str = "news_updater.lock"

# Rolling retention ("always ~3 weeks of news"):
#   - `news` rows (the browseable/translated database) are kept NEWS_RETENTION_DAYS.
#   - `seen` hashes are kept the SAME length: once a story leaves the window,
#     a recycled re-publication is treated as fresh again (the user WANTS
#     recycled news to reach them). Re-push of the same story INSIDE the
#     window is still prevented by semantic dedup (history = the seen ledger).
# Both configurable in config_local.json.
NEWS_RETENTION_DAYS: int = 21
SEEN_RETENTION_DAYS: int = 21

# --no-write mode: run the whole pipeline WITHOUT touching any state (no DB
# writes, no lookup writes, no run history, no Tavily credit usage). The DB
# is opened in-memory. Safe for repeated testing - combine with --dry-run.
NO_WRITE: bool = False

# --lookback-hours=N: ignore each source's last-fetch delta and read the last N
# hours instead. The normal pipeline is purely incremental (it asks each source
# only for what appeared since the previous run), which is right for production
# but makes it impossible to answer "what would the reader have been sent over
# the last four days?". This mode answers exactly that. The repeat gates
# (pushed_stories / event keys) still apply, so nothing already delivered is
# sent twice.
BACKFILL_HOURS: float = 0.0

# Mutable runtime flags & caches mutated during a run.
_DEEPSEEK_EXHAUSTED: bool = False
_CHEAP_CAP_WARNED: bool = False
_SEC_TICKER_CIK_CACHE: dict[str, str] | None = None
_GOOGLE_COOLDOWN_UNTIL: float = 0.0
_PAGE_DATE_USED: int = 0
_HKEX_STOCKID_CACHE: dict[str, Any] = {}

_READ_ERRORS: dict[str, str] = {}

# Progress of the run currently in flight. main() publishes these so the
# top-level crash handler can report how far the run actually got, instead of
# writing a row of zeros that reads like "it ran and found nothing".
_RUN_START: datetime | None = None
_RUN_RECORD: dict[str, Any] | None = None


def _read_json(path: str, default: Any) -> Any:
    """
    Read one JSON file, tolerating a UTF-8 BOM and NEVER failing silently.

    `encoding="utf-8-sig"` matters on Windows: PowerShell 5.1, VS Code's
    "UTF-8 with BOM" and older Notepad all write a BOM, and plain utf-8 makes
    json.load raise. The old code swallowed that and returned {} - so a valid
    config file looked EMPTY, the run printed "No config_local.json found.",
    and the panel showed blank fields that one upload then wrote back over the
    real watchlist and keys.
    """
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception as exc:
        _READ_ERRORS[path] = str(exc)
        print(f"  [error] could not read {os.path.basename(path)}: {exc} "
              f"- using defaults for this file", file=sys.stderr)
        return default


def _write_json(path: str, data: Any) -> None:
    """Atomic write: unique temp file, then os.replace.

    The temp name MUST be unique. It used to be a fixed "<path>.tmp", and three
    paths can write the same file (the cron run, --rediscover and the panel's
    read-only introspection): two writers sharing that name can publish each
    other's half-written buffer, and _read_json swallows the parse error and
    returns {} - which silently resets company_lookup.json and re-buys discovery
    for every ticker. panel_server.config_store._write_json already uses mkstemp
    for exactly this reason."""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-write-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _cfg_int(config: dict[str, Any], key: str, default: int) -> int:
    """Safe int() for config values - a hand-edited non-numeric value must
    not crash the whole run (falls back to the default instead)."""
    try:
        return int(config.get(key, default))
    except Exception:
        return default


def load_config() -> dict[str, Any]:
    res = _read_json(CONFIG_FILE, {})
    return res if isinstance(res, dict) else {}


def load_secrets() -> dict[str, Any]:
    res = _read_json(SECRETS_FILE, {})
    return res if isinstance(res, dict) else {}
