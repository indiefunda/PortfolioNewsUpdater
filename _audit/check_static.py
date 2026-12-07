#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Static checks gate: ruff lint, mypy type-checking, and JS syntax checks.

Gracefully skips a tool only if it is not installed in the host environment;
fails whenever an installed tool reports an error.
"""
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

failures = 0


def run_step(label, cmd):
    global failures
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    ok = proc.returncode == 0
    if not ok:
        failures += 1
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}")
    if not ok:
        out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        for line in out.splitlines()[:40]:
            print("    " + line)


def py_targets():
    targets = []
    for name in ("news_updater.py", "cloud_manager.py", "news_web.py", "open_web.py"):
        p = os.path.join(ROOT, name)
        if os.path.isfile(p):
            targets.append(name)
    for pkg in ("pnu", "panel_server"):
        p = os.path.join(ROOT, pkg)
        if os.path.isdir(p):
            targets.append(pkg)
    return targets


targets = py_targets()

if shutil.which("ruff"):
    run_step("ruff check", ["ruff", "check", *targets])
else:
    print("  [SKIP] ruff not installed")

if shutil.which("mypy"):
    # Type-check the modular packages strictly; top-level legacy scripts stay
    # clean under pyproject.toml overrides.
    mypy_targets = [t for t in targets if t in ("pnu", "panel_server", "open_web.py")]
    if mypy_targets:
        run_step("mypy " + " ".join(mypy_targets), ["mypy", *mypy_targets])
else:
    print("  [SKIP] mypy not installed")

if shutil.which("node"):
    for js_rel in ("web/firebase-boot.js", "panel/panel.js"):
        if os.path.isfile(os.path.join(ROOT, js_rel)):
            run_step(f"node --check {js_rel}", ["node", "--check", js_rel])

if failures:
    print(f"\nRESULT: {failures} FAILURE(S)")
    sys.exit(1)
print("\nRESULT: ALL CHECKS PASSED")
