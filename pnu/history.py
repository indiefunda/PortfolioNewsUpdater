"""Run history ledger, quiet-run heartbeat, and source-health silence warnings."""

from __future__ import annotations

from datetime import datetime
import sys
from typing import Any

from pnu import state
from pnu.config import RUN_HISTORY_LIMIT
from pnu.state import (
    _cfg_int,
    _read_json,
    _write_json,
)
from pnu.telegram import send_telegram

# ---------------------------------------------------------------------------
# Run history (same pattern as the cloud price monitor)
# ---------------------------------------------------------------------------
def load_run_history() -> list[dict[str, Any]]:
    records = _read_json(state.RUN_HISTORY_FILE, [])
    return records if isinstance(records, list) else []


def append_run_record(record: dict[str, Any]) -> None:
    if state.NO_WRITE:
        return
    try:
        records = load_run_history()
        records.insert(0, record)
        records = records[:RUN_HISTORY_LIMIT]
        _write_json(state.RUN_HISTORY_FILE, records)
    except Exception as exc:
        print(f"  [error] could not write run history: {exc}", file=sys.stderr)


# How many consecutive empty runs before a source is called broken rather than
# quiet. A source returning nothing looks identical to a quiet news day, and a
# source that has been silently empty for weeks shows green badges everywhere.
SOURCE_SILENT_RUNS = 5

# Quiet-run heartbeat. A run that finds nothing and a run that never happened
# look IDENTICAL from the phone: both are silence. When two scheduled runs in a
# row deliver nothing, that silence stops being evidence of health, so one short
# line is sent to say the pipeline is alive and the news is just thin.
# `heartbeat_after_quiet_runs` = how many consecutive zero-delivery runs trigger
# it (0 disables); `heartbeat_reminder_every` = if the quiet stretch continues,
# remind every N runs (so an outage can't hide behind "it's just quiet" forever)
# without a message after every single run.
HEARTBEAT_AFTER_QUIET_RUNS = 2
HEARTBEAT_REMINDER_EVERY = 4


def quiet_run_streak(history: list[dict[str, Any]] | None, status: str | None = "ran", sent: int = 0) -> int:
    """
    Consecutive completed runs that delivered nothing, counting THIS one.

    Only successful runs count. A run recorded as error/interrupted means we do
    not know whether anything arrived, so it ENDS the streak rather than being
    reported as "quiet" - a failed delivery must never look like a quiet day.
    History is newest-first (append_run_record inserts at 0).
    """
    if status != "ran" or (sent or 0) > 0:
        return 0
    streak = 1
    for rec in history or []:
        if rec.get("status") != "ran" or (rec.get("sent_items") or 0) > 0:
            break
        streak += 1
    return streak


def heartbeat_due(history: list[dict[str, Any]] | None, status: str | None = "ran", sent: int = 0,
                  after: int = HEARTBEAT_AFTER_QUIET_RUNS,
                  every: int = HEARTBEAT_REMINDER_EVERY) -> bool:
    """
    True when this quiet streak has earned a heartbeat message.

    State-based rather than "every Nth run": if no heartbeat has been sent yet in
    the current quiet streak it fires as soon as the threshold is met - including
    when the feature is deployed mid-stretch, so a user who is already wondering
    why the phone is silent gets an answer on the next run. Once it has fired, the
    next one waits `every` runs, so a long quiet stretch is a reminder twice a
    week, not a message after every run.
    """
    if after <= 0 or status != "ran" or (sent or 0) > 0:
        return False
    quiet = 0
    for rec in history or []:
        if rec.get("status") != "ran" or (rec.get("sent_items") or 0) > 0:
            break
        if rec.get("heartbeat_sent"):
            return quiet >= max(1, every)
        quiet += 1
    return quiet + 1 >= after


_MONTH_ABBR = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _friendly_run_time(stamp):
    """'2026-10-21 09:15:10 EDT' -> '21 Oct 09:15 ET' (history is already ET)."""
    try:
        d = datetime.strptime(str(stamp or "")[:19], "%Y-%m-%d %H:%M:%S")
        return f"{d.day} {_MONTH_ABBR[d.month - 1]} {d.strftime('%H:%M')} ET"
    except Exception:
        return str(stamp or "?")


def build_quiet_heartbeat(record: dict[str, Any], streak: int, history: list[dict[str, Any]] | None, label: str = "") -> str:
    """The heartbeat text: what ran, what it found, and when you last heard from it."""
    when = _friendly_run_time(record.get("timestamp"))
    if label and label != "manual":
        when += f" ({label})"
    lines = [
        f"\u2705 PortfolioNewsUpdater is alive \u2014 {streak} quiet runs in a row.",
        "",
        f"{when}: {record.get('new_items') or 0} new candidate(s) across "
        f"{record.get('tickers_checked') or 0} ticker(s), 0 pushed "
        f"(repeats, duplicates or below the push bar).",
    ]
    last = next((r for r in (history or [])
                 if (r.get("sent_items") or 0) > 0), None)
    if last:
        lines.append(f"Last delivery: {_friendly_run_time(last.get('timestamp'))} "
                     f"\u2014 {last.get('sent_items')} item(s).")
    else:
        lines.append("No delivery recorded yet.")
    stats = record.get("source_stats") or {}
    if stats:
        answered = sum(1 for s in stats.values() if (s or {}).get("fetched"))
        failed = sorted(n for n, s in stats.items() if (s or {}).get("failed"))
        src = f"Sources: {answered}/{len(stats)} returned items"
        src += f", {len(failed)} failed ({', '.join(failed[:4])})." \
            if failed else ", none failed."
        lines.append(src)
    lines += ["",
              "Nothing to fix \u2014 the scheduled runs completed; it is just a "
              "quiet news stretch. Runs continue at 00:00 / 09:15 ET, Mon\u2013Fri."]
    return "\n".join(lines)


def maybe_send_quiet_heartbeat(record: dict[str, Any], config: dict[str, Any], token: str, chat_id: str, label: str = "",
                               dry_run: bool = False) -> bool:
    """
    Send the heartbeat when the quiet streak has earned one.

    Sent as PLAIN TEXT on purpose: there is no article title or URL in it to
    escape, so nothing in a headline can make Telegram reject the one message
    that proves the bot is alive. It marks no news row as pushed and writes
    nothing to the push ledger - it is a status line, not a digest.
    """
    after = _cfg_int(config, "heartbeat_after_quiet_runs",
                     HEARTBEAT_AFTER_QUIET_RUNS)
    every = _cfg_int(config, "heartbeat_reminder_every",
                     HEARTBEAT_REMINDER_EVERY)
    if after <= 0 or label == "manual":
        return False
    history = load_run_history()
    streak = quiet_run_streak(history, record.get("status"),
                              record.get("sent_items") or 0)
    if not heartbeat_due(history, record.get("status"),
                         record.get("sent_items") or 0, after, every):
        return False
    message = build_quiet_heartbeat(record, streak, history, label)
    if dry_run:
        print("\n" + "=" * 60)
        print("DRY RUN - quiet-run heartbeat (would be sent to Telegram):")
        print("=" * 60)
        print(message)
        print("=" * 60)
        return False
    if not (token and chat_id):
        print("  Quiet-run heartbeat is due, but Telegram is not configured.")
        return False
    ok, _ = send_telegram(token, chat_id, message, parse_mode="")
    if ok:
        record["heartbeat_sent"] = True
        print(f"  Quiet-run heartbeat sent ({streak} run(s) in a row with no "
              f"delivery).")
    else:
        print("  [warn] Could not send the quiet-run heartbeat.", file=sys.stderr)
    return ok


def source_health_warnings(source_stats: dict[str, Any] | None, history: list[dict[str, Any]] | None = None, runs: int = SOURCE_SILENT_RUNS) -> list[str]:
    """
    Sources that fetched items successfully but kept NONE, for several runs.

    Needs real evidence: it reads the stored run history, so it stays quiet until
    at least 'runs'-1 previous runs recorded the same source (older records have
    no `source_stats` field and are ignored rather than counted as zeros).
    """
    history = load_run_history() if history is None else history
    # Run history is newest-first (append_run_record inserts at 0), so the most
    # recent (runs - 1) completed runs are simply its head.
    recent = list(history or [])[:max(0, runs - 1)] if runs > 1 else []
    out = []
    for name, st in sorted((source_stats or {}).items()):
        if st.get("failed") or st.get("fetched") or st.get("wire_items"):
            continue                      # producing, or failing loudly
        seen = [((r.get("source_stats") or {}).get(name) or {}) for r in recent]
        # Stay quiet until the full window has recorded this source: otherwise a
        # freshly deployed field would warn on its first run.
        if len(recent) < max(1, runs - 1) or not seen or any(not s for s in seen):
            continue
        if all(s.get("fetched") == 0 and not s.get("wire_items") and not s.get("failed") for s in seen):
            out.append(f"{name} kept 0 items across {len(seen) + 1} runs - it may be "
                       f"broken (the delta still advances, so nothing is retried).")
    return out
