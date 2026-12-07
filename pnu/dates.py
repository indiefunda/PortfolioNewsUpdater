"""Date parsing, timezone normalization, freshness gates, and fiscal-period checks."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone, tzinfo
from email.utils import parsedate_to_datetime
from typing import Any, Mapping

from pnu.config import BEIJING, EASTERN, MAX_NEWS_AGE_HOURS

# Local-time anchor for a date-only publish date (see _is_date_only).
NOON_HOUR = 12

_NAMED_TZ_OFFSETS: dict[str, tzinfo] = {
    "UTC": timezone.utc,
    "GMT": timezone.utc,
    "UT": timezone.utc,
    "EDT": timezone(timedelta(hours=-4)),
    "EST": timezone(timedelta(hours=-5)),
    "CDT": timezone(timedelta(hours=-5)),
    "CST": timezone(timedelta(hours=-6)),
    "MDT": timezone(timedelta(hours=-6)),
    "MST": timezone(timedelta(hours=-7)),
    "PDT": timezone(timedelta(hours=-7)),
    "PST": timezone(timedelta(hours=-8)),
    "HKT": timezone(timedelta(hours=8)),
    "SGT": timezone(timedelta(hours=8)),
}


def _is_date_only(s: Any) -> bool:
    """True for 'YYYY-MM-DD' / 'YYYY/MM/DD' (no time component) strings.

    Search APIs (EXA, Tavily) often return a date with no time. Parsing that
    as midnight invents an exact time that the source never gave - which then
    drives the freshness gates and the 📅 date in the digest. We anchor
    date-only values at noon of that local day instead: still honest to the
    day, and never 'yesterday' because of a timezone shift.
    """
    txt = str(s or "").strip()
    return bool(re.fullmatch(r"\d{4}[-/]\d{2}[-/]\d{2}", txt))


def _parse_pub(s: Any, naive_tz: tzinfo = EASTERN) -> datetime | None:
    """
    Parse a publish-date string to an aware datetime (Eastern), or None.
    Handles the formats the sources actually emit:
      - ISO 8601 with or without fractional seconds, 'Z' or offsets
        (Tavily: 2026-08-15T10:22:33.123Z)
      - 'YYYY-MM-DD HH:MM:SS' / 'YYYY-MM-DD' / 'YYYY/MM/DD ...' / 'YYYY/MM/DD'
      - RFC 822 / RFC 1123 (Google News RSS: 'Sat, 15 Aug 2026 05:00:00 GMT')
    Naive dates are assumed to be 'naive_tz' (Eastern by default; Chinese
    sources pass Asia/Shanghai - see _zh_date_to_et). A DATE-ONLY value is
    anchored at 12:00 local rather than midnight (see _is_date_only).
    """
    if not s:
        return None
    raw = str(s).strip()
    date_only = _is_date_only(raw)
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=naive_tz)
            if date_only:
                dt = dt.replace(hour=NOON_HOUR, minute=0, second=0, microsecond=0)
        return dt.astimezone(EASTERN)
    except Exception:
        pass
    # RFC 822 / RFC 1123 (handles numeric offsets + standard zone names like
    # GMT/UTC/EDT/EST/PDT/PST even on a UTC Linux VM where strptime("%Z") fails).
    if "," in raw:
        try:
            dt_rfc = parsedate_to_datetime(raw)
            if dt_rfc is not None:
                if dt_rfc.tzinfo is None:
                    tz_tok = raw.split()[-1].upper()
                    dt_rfc = dt_rfc.replace(tzinfo=_NAMED_TZ_OFFSETS.get(tz_tok, naive_tz))
                return dt_rfc.astimezone(EASTERN)
        except Exception:
            pass
        # Fallback for RFC-like strings with named tz abbreviations strptime
        # rejects on a UTC VM (e.g., "Sat, 15 Aug 2026 05:00:00 PDT").
        m_tz = re.match(r"^(.+?)\s+([A-Za-z]{2,4})$", raw)
        if m_tz and m_tz.group(2).upper() in _NAMED_TZ_OFFSETS:
            tz_obj = _NAMED_TZ_OFFSETS[m_tz.group(2).upper()]
            for fmt in ("%a, %d %b %Y %H:%M:%S", "%d %b %Y %H:%M:%S"):
                try:
                    dt_fb = datetime.strptime(m_tz.group(1).strip(), fmt).replace(tzinfo=tz_obj)
                    return dt_fb.astimezone(EASTERN)
                except Exception:
                    continue
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d",
                # Numeric offsets BEFORE the named-zone form: strptime drops the
                # zone for %Z and returns a naive datetime, which used to be
                # stamped with naive_tz - so every Tavily "… GMT" timestamp was
                # stored 4-5 hours in the FUTURE.
                "%a, %d %b %Y %H:%M:%S %z",
                "%a, %d %b %Y %H:%M:%S %Z",
                "%a, %d %b %Y %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z",
                "%Y-%m-%dT%H:%M:%SZ"):
        try:
            dt_p = datetime.strptime(raw, fmt)
            if dt_p.tzinfo is None:
                tz: tzinfo = naive_tz
                if fmt.endswith("%Z"):
                    tz_tok = raw.split()[-1].upper()
                    tz = _NAMED_TZ_OFFSETS.get(tz_tok, tz)
                dt_p = dt_p.replace(tzinfo=tz)
                if date_only:
                    dt_p = dt_p.replace(hour=NOON_HOUR, minute=0, second=0)
            return dt_p.astimezone(EASTERN)
        except Exception:
            continue
    return None


def _pub_before_since(
    raw_date: Any,
    pub_dt: datetime | None,
    since_dt: datetime | None,
) -> bool:
    """
    True when an item's publish time is strictly older than `since_dt`.

    DATE-ONLY strings (SEC filing_date, URL-extracted dates, date-only Tavily
    hits) are anchored at 12:00 ET by _parse_pub. Comparing 12:00 ET against an
    evening run's `since_dt` (e.g. 17:00 ET on the same day) dropped EVERY
    after-hours filing as older_than_delta. For date-only values, compare by
    calendar day instead - the `seen` ledger prevents same-day duplicates.
    """
    if since_dt is None or pub_dt is None:
        return False
    if _is_date_only(raw_date):
        return pub_dt.astimezone(EASTERN).date() < since_dt.astimezone(EASTERN).date()
    return pub_dt < since_dt


def _normalize_pub(s: Any, naive_tz: tzinfo = EASTERN) -> str:
    """ISO-ish string for the DB, or ''."""
    dt = _parse_pub(s, naive_tz=naive_tz)
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else ""


def _zh_date_to_et(s: Any) -> str:
    """
    Normalize a Chinese-source date string (Beijing wall-clock: Eastmoney
    search dates, Eastmoney 7x24 showTime, Sina 7x24 create_time) to an
    Eastern-time 'YYYY-MM-DD HH:MM:SS' string ('' if unparseable). Doing this
    at the fetcher boundary means every downstream consumer - the delta
    filters, published_at storage, digest ordering - sees consistent ET.
    """
    return _normalize_pub(s, naive_tz=BEIJING)


def _is_stale_item(item: Mapping[str, Any], max_age_hours: float = MAX_NEWS_AGE_HOURS) -> bool:
    """
    True if the item's publish time PARSES and is older than max_age_hours.
    This is the hard freshness backstop: search engines/APIs (EXA neural
    search especially) sometimes ignore their own date filters and serve
    months-old stories as "new"; whatever a source claims, nothing older
    than this window may enter the pipeline. Undated items return False
    here (nothing to check) - the per-source delta filters handle those
    where a usable date exists.
    """
    try:
        hours = float(max_age_hours)
    except Exception:
        hours = float(MAX_NEWS_AGE_HOURS)
    if hours <= 0:
        return False  # backstop disabled via config (max_news_age_hours: 0)
    dt = _parse_pub(item.get("date", "") or item.get("published_at", ""))
    if dt is None:
        return False
    return dt < datetime.now(EASTERN) - timedelta(hours=hours)


def _item_age_hours(item: Mapping[str, Any]) -> float | None:
    """Age in hours from the item's publish time to now, or None if undated."""
    dt = _parse_pub(item.get("published_at") or item.get("date") or "")
    if dt is None:
        return None
    return (datetime.now(EASTERN) - dt).total_seconds() / 3600.0


# ---------------------------------------------------------------------------
# Stale fiscal period: the evergreen-page trap
# ---------------------------------------------------------------------------
PERIOD_STALE_DAYS = 150
_PERIOD_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bQ([1-4])\s*(?:FY\s*)?(20\d{2})\b", re.I),          # Q4 FY2025
    re.compile(r"\b(20\d{2})\s*Q([1-4])\b", re.I),                     # 2026 Q3
    re.compile(r"\bFY\s*(20\d{2})\b", re.I),                           # FY2025
    re.compile(r"\b(first|second|third|fourth)\s+quarter\s+(?:of\s+)?(20\d{2})\b", re.I),
    re.compile(r"\b(first|second|third|fourth)\s+quarter\s+(?:of\s+)?(?:fiscal\s+)?(20\d{2})\b", re.I),
    re.compile(r"(20\d{2})\s*年\s*第?\s*([一二三四1-4])\s*季度"),        # 2026年第三季度
    re.compile(r"第\s*([一二三四1-4])\s*季度\s*[（(]?\s*(20\d{2})"),      # 第三季度（2026）
)
_ZH_NUM: dict[str, int] = {"一": 1, "二": 2, "三": 3, "四": 4, "1": 1, "2": 2, "3": 3, "4": 4}
_EN_ORD: dict[str, int] = {"first": 1, "second": 2, "third": 3, "fourth": 4}


def stale_fiscal_period(
    text: Any,
    now: datetime | None = None,
    max_age_days: float | None = None,
) -> bool:
    """
    True when a headline names a fiscal period that ended too long ago.

    False when no period is named - most headlines name none, and this must
    never drop an item that does not actually claim a period.
    """
    t = str(text or "")
    if not t:
        return False
    now_dt = now or datetime.now(EASTERN)
    limit = float(PERIOD_STALE_DAYS) if max_age_days is None else float(max_age_days)
    end_dates: list[datetime] = []
    for pat in _PERIOD_RES:
        for m in pat.finditer(t):
            quarter: int | None = None
            year: int | None = None
            for g in m.groups():
                if not g:
                    continue
                word = str(g).lower()
                if word in _EN_ORD:
                    quarter = _EN_ORD[word]
                elif re.fullmatch(r"[1-4一二三四]", str(g)):
                    quarter = _ZH_NUM.get(str(g))
                elif re.fullmatch(r"20\d{2}", str(g)):
                    year = int(g)
            if year is None:
                continue
            if quarter:
                month = quarter * 3
                if month == 12:
                    end = datetime(year, 12, 31, tzinfo=EASTERN)
                else:
                    # Last day of the quarter's final month (Q2 -> 30 June).
                    end = datetime(year, month + 1, 1, tzinfo=EASTERN) - timedelta(days=1)
            else:
                end = datetime(year, 12, 31, tzinfo=EASTERN)
            end_dates.append(end)
    if not end_dates:
        return False
    # Judge comparative headlines ("Q3 2026 vs FY2025") by the NEWEST period named.
    return (now_dt - max(end_dates)).days > limit


def _date_from_url(url: Any) -> str:
    """
    Pull a filing date out of a URL.

    HKEXnews document URLs carry it (`/2026/0727/2026072700039.pdf`) and so do
    Stockstar announcement ids (`AN2026101600036209`). The API often returns
    `date: null` for PDFs, and without a date the freshness gate would drop
    them.
    """
    text = str(url or "")
    m = re.search(r"/(20\d{2})/(\d{2})(\d{2})/", text)
    if not m:
        # Stockstar: AN2026101600036209 (date + sequence, no separator).
        m = re.search(r"AN(20\d{2})(\d{2})(\d{2})", text)
    if not m:
        m = re.search(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)", text)
    if m and 1 <= int(m.group(2)) <= 12 and 1 <= int(m.group(3)) <= 31:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return ""
