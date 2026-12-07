"""HKEX official filing lookup and fetcher for dual-listed Chinese ADRs / HK stocks."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import re
import sys

import requests
from typing import Any

from pnu import state
from pnu.config import (
    BEIJING,
    EASTERN,
    KNOWN_HK_CODES,
    WIRE_HEADERS,
)
from pnu.dates import (
    _date_from_url,
    _parse_pub,
    _pub_before_since,
)
from pnu.dedup import (
    is_chinese,
    strip_tags,
)

# ---------------------------------------------------------------------------
# HKEX Official Filings (dual-listed Chinese ADRs + HK stocks: 03660, 06623...)
# ---------------------------------------------------------------------------
# HKEX's titleSearchServlet requires the internal numeric `stockId`, NOT the
# 5-digit stock code - that is why passing "00700" directly returned 0 rows.
# Resolving code/name via `prefix.do` first yields the real `stockId`, giving
# clean, real-time Inside Information, Earnings Dates, Buyback disclosures
# (Next Day Disclosure Returns) and Connected Transactions hours before US open.
HKEX_PREFIX_API = "https://www1.hkexnews.hk/search/prefix.do"
HKEX_SEARCH_API = "https://www1.hkexnews.hk/search/titleSearchServlet.do"
HKEX_ROUTINE_RE = re.compile(
    r"(?:證券變動月報表|证券变动月报表|monthly return of equity issuer|"
    r"公司資料表|company information sheet|list of directors and their role)",
    re.IGNORECASE,
)

def resolve_hkex_stock(hk_code: str = "", ticker: str = "", name_zh: str = "", raise_on_error: bool = False) -> tuple[str, str, str] | None:
    """Resolve an HKEX 5-digit code (e.g. '03660') to (stockId, code, name)."""
    code = re.sub(r"\D", "", str(hk_code or ""))
    if not code and ticker:
        tk = str(ticker).strip().upper()
        if tk.endswith(".HK"):
            code = re.sub(r"\D", "", tk[:-3]).zfill(5)
        elif tk in KNOWN_HK_CODES:
            code = KNOWN_HK_CODES[tk]
    if code:
        code = code.zfill(5)[:5]
    query = code or str(name_zh or "").strip()
    if not query:
        return None
    if query in state._HKEX_STOCKID_CACHE:
        return state._HKEX_STOCKID_CACHE[query]
    try:
        resp = requests.get(
            HKEX_PREFIX_API,
            params={"callback": "cb", "lang": "ZH", "type": "A",
                    "name": query, "market": "SEHK"},
            headers={**WIRE_HEADERS,
                     "Referer": "https://www1.hkexnews.hk/search/titlesearch.xhtml?lang=zh"},
            timeout=15,
        )
        resp.raise_for_status()
        txt = resp.text.strip()
        lpar, rpar = txt.find("("), txt.rfind(")")
        if lpar < 0 or rpar <= lpar:
            raise ValueError("unexpected HKEX prefix.do response format")
        data = json.loads(txt[lpar + 1:rpar])
        infos = data.get("stockInfo") or []
        pick = None
        for info in infos:
            c = str(info.get("code") or "").zfill(5)
            if code and c == code:
                pick = info
                break
        # Never fall back to infos[0] when an explicit HK code failed to match:
        # prefix.do returns unrelated prefix-matching stocks/warrants.
        if pick is None and not code and len(infos) == 1:
            pick = infos[0]
        if not pick or not pick.get("stockId"):
            state._HKEX_STOCKID_CACHE[query] = None
            return None
        res = (str(pick["stockId"]), str(pick.get("code") or code).zfill(5),
               str(pick.get("name") or "").strip())
        state._HKEX_STOCKID_CACHE[query] = res
        return res
    except Exception as exc:
        print(f"  [warn] HKEX stock lookup '{query}' failed: {exc}", file=sys.stderr)
        if raise_on_error:
            raise
        return None


def fetch_hkex_filings(ticker: str, since_dt: datetime | None = None, hk_code: str = "", name_zh: str = "", limit: int = 20) -> list[dict[str, Any]] | None:
    """
    Official HKEXnews filings for a dual-listed ADR (e.g. QFIN 03660, LU 06623)
    or HK stock. Returns a list of items, [] when not HK-listed, or None on
    network/API failure.
    """
    try:
        resolved = resolve_hkex_stock(hk_code=hk_code, ticker=ticker,
                                      name_zh=name_zh, raise_on_error=True)
    except Exception:
        return None
    if not resolved:
        return []
    stock_id, code, sname = resolved
    now_hk = datetime.now(BEIJING)
    from_dt = (since_dt.astimezone(BEIJING) - timedelta(days=1)
               if since_dt else now_hk - timedelta(days=14))
    try:
        resp = requests.get(
            HKEX_SEARCH_API,
            params={
                "sortDir": "0", "sortByOptions": "DateTime", "category": "0",
                "market": "SEHK", "stockId": stock_id, "documentType": "-1",
                "fromDate": from_dt.strftime("%Y%m%d"),
                "toDate": (now_hk + timedelta(days=1)).strftime("%Y%m%d"),
                "title": "", "searchType": "0",
                "t1code": "-2", "t2Gcode": "-2", "t2code": "-2",
                "rowRange": str(limit), "lang": "ZH",
            },
            headers={**WIRE_HEADERS,
                     "Referer": "https://www1.hkexnews.hk/search/titlesearch.xhtml?lang=zh"},
            timeout=20,
        )
        resp.raise_for_status()
        payload = resp.json() or {}
        # HKEX returns {"result": "null"} when 0 filings match the window.
        rows = json.loads(payload.get("result") or "[]") or []
        if not isinstance(rows, list):
            rows = []
    except Exception as exc:
        print(f"  [error] HKEX {ticker} ({code}): {exc}", file=sys.stderr)
        return None
    items = []
    for row in rows:
        raw_title = strip_tags(str(row.get("TITLE") or "")).strip()
        if not raw_title or HKEX_ROUTINE_RE.search(raw_title):
            continue
        link = str(row.get("FILE_LINK") or "").strip()
        url = (f"https://www1.hkexnews.hk{link}"
               if link.startswith("/") else link)
        # DATE_TIME is "DD/MM/YYYY HH:MM" in Hong Kong (UTC+8, same as BEIJING).
        dt_str = str(row.get("DATE_TIME") or "").strip()
        date_et = ""
        try:
            dt_hk = datetime.strptime(dt_str, "%d/%m/%Y %H:%M").replace(tzinfo=BEIJING)
            date_et = dt_hk.astimezone(EASTERN).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            date_et = _date_from_url(url)
        pub_dt = _parse_pub(date_et)
        if _pub_before_since(date_et, pub_dt, since_dt):
            continue
        short_cat = strip_tags(str(row.get("SHORT_TEXT") or "")).strip()
        prefix = f"{sname} ({code}.HK)" if sname else f"{code}.HK"
        title = f"{prefix}: {raw_title}"
        items.append({
            "source": "HKEX",
            "ticker": ticker,
            "id": str(row.get("NEWS_ID") or url or title),
            "title": title,
            "url": url,
            "date": date_et,
            "lang": "zh" if is_chinese(title) else "en",
            "snippet": short_cat[:300],
        })
    return items
