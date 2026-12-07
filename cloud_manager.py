#!/usr/bin/env python3
"""
PortfolioNewsUpdater - local Windows control panel.

Thin entrypoint and backwards-compatible facade over `panel_server/` and
`panel/{index.html,panel.css,panel.js}`.

Run it with:   python cloud_manager.py
Then open:     http://localhost:8001
"""
from __future__ import annotations

import gc
import os
import shutil
import sys
import types
import webbrowser

_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from panel_server import config_store, gcloud_cli, http_api
from panel_server.config_store import *
from panel_server.gcloud_cli import *
from panel_server.http_api import *

_SUBMODULES = (config_store, gcloud_cli, http_api)


class _PanelFacade(types.ModuleType):
    """Forward attribute mutations (including unittest.mock.patch) to submodules."""

    def __getattr__(self, name: str):
        for mod in _SUBMODULES:
            if hasattr(mod, name):
                return getattr(mod, name)
        raise AttributeError(f"module {self.__name__!r} has no attribute {name!r}")

    def __setattr__(self, name: str, value) -> None:
        super().__setattr__(name, value)
        for mod in _SUBMODULES:
            if hasattr(mod, name):
                setattr(mod, name, value)


def _install_facade() -> None:
    g = globals()
    for obj in gc.get_referrers(g):
        if isinstance(obj, types.ModuleType) and obj.__dict__ is g:
            obj.__class__ = _PanelFacade
            break


_install_facade()

if __name__ == "__main__":
    main()
