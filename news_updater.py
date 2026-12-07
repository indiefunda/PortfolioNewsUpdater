#!/usr/bin/env python3
"""
PortfolioNewsUpdater - free stock news monitor (v2 - Chinese-first).

Thin CLI entrypoint and backward-compatible facade over the ``pnu`` package.
Runs on a Google Cloud "Always Free" e2-micro VM, Mon-Fri at 00:00 and 09:15 ET,
collecting SEC EDGAR, HKEX, Yahoo/Seeking Alpha, RSS/Google News, Eastmoney,
Guba, Baidu, 7x24 Chinese wires, Tavily, EXA, and DeepSeek Search into SQLite,
running entity-verified AI analysis, and delivering ranked digests to Telegram.
"""

import gc as _gc
import os
import sys
import types as _types
from datetime import datetime, time as dtime, timedelta, timezone
import json
import re
import sqlite3
import time

import feedparser
import requests

# Never crash printing Chinese titles on a non-UTF-8 console (e.g. Windows
# cp1252) - re-encode instead of raising.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from pnu import (
    adhoc as _pnu_adhoc,
    ai as _pnu_ai,
    cli as _pnu_cli,
    config as _pnu_config,
    dates as _pnu_dates,
    db as _pnu_db,
    dedup as _pnu_dedup,
    discovery as _pnu_discovery,
    history as _pnu_history,
    macro as _pnu_macro,
    pipeline as _pnu_pipeline,
    relevance as _pnu_relevance,
    state as _pnu_state,
    telegram as _pnu_telegram,
)
from pnu.fetchers import (
    china as _pnu_f_china,
    hkex as _pnu_f_hkex,
    rss as _pnu_f_rss,
    search as _pnu_f_search,
    sec as _pnu_f_sec,
)

_PNU_SUBMODULES = (
    _pnu_state,
    _pnu_config,
    _pnu_dates,
    _pnu_dedup,
    _pnu_db,
    _pnu_telegram,
    _pnu_history,
    _pnu_relevance,
    _pnu_ai,
    _pnu_f_sec,
    _pnu_f_hkex,
    _pnu_f_rss,
    _pnu_f_china,
    _pnu_f_search,
    _pnu_discovery,
    _pnu_macro,
    _pnu_adhoc,
    _pnu_cli,
    _pnu_pipeline,
)

# Live mutable state attributes owned by `pnu.state`. Served directly from
# `_pnu_state` (never shadowed in `news_updater.__dict__`) so mutations inside
# `pnu.*` are always visible and `unittest.mock.patch.object` sees live values.
_LIVE_STATE_ATTRS = frozenset({
    "BASE_DIR", "CONFIG_FILE", "SECRETS_FILE", "DB_FILE",
    "RUN_HISTORY_FILE", "TAVILY_USAGE_FILE", "EXA_USAGE_FILE",
    "DEEPSEEK_USAGE_FILE", "COMPANY_LOOKUP_FILE", "SEC_VALIDATE_FILE",
    "RUN_LOCK_FILE", "NEWS_RETENTION_DAYS", "SEEN_RETENTION_DAYS",
    "NO_WRITE", "BACKFILL_HOURS", "SEC_AVAILABLE", "Company", "set_identity",
    "_DEEPSEEK_EXHAUSTED", "_CHEAP_CAP_WARNED", "_SEC_TICKER_CIK_CACHE",
    "_GOOGLE_COOLDOWN_UNTIL", "_PAGE_DATE_USED", "_HKEX_STOCKID_CACHE",
    "_READ_ERRORS", "_RUN_START", "_RUN_RECORD",
})
_LIVE_STATE_PREV: dict[str, list] = {}

# Re-export non-live package symbols onto this facade module so existing
# callers and `_audit/` tests importing `news_updater` work transparently.
_SKIP_EXPORT = frozenset({"annotations", "state"}) | _LIVE_STATE_ATTRS
for _mod in _PNU_SUBMODULES:
    for _name, _val in _mod.__dict__.items():
        if _name.startswith("__") or _name in _SKIP_EXPORT:
            continue
        if isinstance(_val, _types.ModuleType):
            continue
        globals()[_name] = _val


class _UpdaterFacade(_types.ModuleType):
    def __getattr__(self, name):
        live = super().__getattribute__("_LIVE_STATE_ATTRS")
        if name in live:
            return getattr(super().__getattribute__("_pnu_state"), name)
        raise AttributeError(f"module {self.__name__!r} has no attribute {name!r}")

    def __setattr__(self, name, value):
        live = super().__getattribute__("_LIVE_STATE_ATTRS")
        if name in live:
            st = super().__getattribute__("_pnu_state")
            prev = super().__getattribute__("_LIVE_STATE_PREV")
            stack = prev.setdefault(name, [])
            stack.append(getattr(st, name))
            if len(stack) > 16:
                del stack[:-16]
            setattr(st, name, value)
            return
        super().__setattr__(name, value)
        for mod in super().__getattribute__("_PNU_SUBMODULES"):
            if name in mod.__dict__:
                setattr(mod, name, value)

    def __delattr__(self, name):
        live = super().__getattribute__("_LIVE_STATE_ATTRS")
        if name in live:
            st = super().__getattribute__("_pnu_state")
            prev = super().__getattribute__("_LIVE_STATE_PREV")
            stack = prev.get(name)
            if stack:
                setattr(st, name, stack.pop())
            return
        super().__delattr__(name)

    def __dir__(self):
        return sorted(set(super().__dir__()) | super().__getattribute__("_LIVE_STATE_ATTRS"))


for _obj in _gc.get_referrers(globals()):
    if isinstance(_obj, _types.ModuleType) and _obj.__dict__ is globals():
        _obj.__class__ = _UpdaterFacade
        break


if __name__ == "__main__":
    try:
        _pnu_pipeline.main()
    except (Exception, KeyboardInterrupt) as exc:
        # Never die silently: log the traceback AND record it in the run history
        # so the panel shows what happened (and how far the run got).
        # KeyboardInterrupt is a BaseException, so it needs naming explicitly -
        # `except Exception` alone would let Ctrl-C escape unrecorded.
        import traceback
        try:
            traceback.print_exc()
        except Exception:
            pass
        try:
            _pnu_pipeline._record_crash(exc)
        except Exception:
            pass
        sys.exit(130 if isinstance(exc, KeyboardInterrupt) else 1)
