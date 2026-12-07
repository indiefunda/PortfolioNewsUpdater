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
    models as _pnu_models,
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

# Re-export every package symbol onto this facade module so existing callers
# and `_audit/` tests importing `news_updater` continue to work transparently.
_SKIP_EXPORT = frozenset({"annotations", "state"})
for _mod in _PNU_SUBMODULES:
    for _name, _val in _mod.__dict__.items():
        if _name.startswith("__") or _name in _SKIP_EXPORT:
            continue
        if isinstance(_val, _types.ModuleType):
            continue
        globals()[_name] = _val

# Live state attributes always read through `pnu.state` so mutations made inside
# `pnu.*` (e.g. `state.NO_WRITE = True` or `state._RUN_RECORD = ...`) are
# immediately visible when accessed as `news_updater.<ATTR>`.
_LIVE_STATE_ATTRS = frozenset(
    k for k, v in _pnu_state.__dict__.items()
    if not k.startswith("__") and not isinstance(v, _types.ModuleType) and not callable(v)
)


class _UpdaterFacade(_types.ModuleType):
    def __getattribute__(self, name):
        live = super().__getattribute__("_LIVE_STATE_ATTRS")
        if name in live:
            return getattr(super().__getattribute__("_pnu_state"), name)
        return super().__getattribute__(name)

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        for mod in super().__getattribute__("_PNU_SUBMODULES"):
            if name in mod.__dict__:
                setattr(mod, name, value)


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
