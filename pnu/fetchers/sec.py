"""SEC EDGAR filing fetcher (official JSON + edgartools) and weekly ticker validation."""

from __future__ import annotations

from datetime import datetime, timedelta
import re
import sys

import requests
from typing import Any

from pnu import state
from pnu.config import (
    EASTERN,
    SEC_IDENTITY,
    SEC_USER_AGENT,
    US_SYMBOL_RE,
)
from pnu.dates import (
    _parse_pub,
    _pub_before_since,
)
from pnu.db import is_new
from pnu.dedup import strip_tags
from pnu.state import _read_json

# ---------------------------------------------------------------------------
# SEC EDGAR (via edgartools)
# ---------------------------------------------------------------------------
# Form types that matter to an investor. Includes the company's own reports
# AND ownership filings. Note: US-listed Chinese ADRs are FOREIGN PRIVATE
# ISSUERS - they file 6-K (all material events) and 20-F (annual), NOT 8-K
# or 10-K, and they are exempt from Section 16, so Form 4 (insider trades)
# never appears for them; form "3" (new insider initial ownership) does.
SEC_FORMS = [
    "8-K", "8-K/A", "10-Q", "10-K", "6-K", "6-K/A", "20-F", "F-1", "424B3",
    "424B4", "DEF 14A", "3", "4", "144",
    "SCHEDULE 13D", "SC 13D", "SCHEDULE 13D/A", "SC 13D/A",
    "SCHEDULE 13G", "SC 13G", "SCHEDULE 13G/A", "SC 13G/A",
    "SC 13E-3", "SC 13E-4", "25", "13F-HR",
]


def _extract_sec_substance(form, text):
    """
    Best-effort extraction of WHAT a filing is about from its primary
    document text. Returns (title_suffix, snippet); ('', '') when nothing
    useful is found (caller keeps the plain "form filed date" title).

      - 6-K (the workhorse for Chinese ADRs): the "INFORMATION CONTAINED IN
        THIS REPORT ON FORM 6-K" paragraph (e.g. "...issued a press release
        announcing financial results...").
      - 8-K / 8-K/A (US companies): the Item codes (Item 1.01, 5.02, ...).
      - Form 4 / Form 3 (US companies): insider name + buy/sell + shares.
    """
    if not text:
        return "", ""
    flat = re.sub(r"\s+", " ", text)
    if form in ("6-K", "6-K/A"):
        m = re.search(r"INFORMATION CONTAINED IN THIS REPORT ON FORM 6-K\s*(.+)",
                      flat, re.IGNORECASE)
        para = (m.group(1).strip() if m else "")
        if len(para) < 20:
            return "", ""
        first_sent = re.split(r"(?<=[.!?])\s+", para)[0].strip()
        return first_sent[:130], para[:300]
    if form in ("8-K", "8-K/A"):
        found = []
        for it in re.findall(r"Item\s+(\d\.\d{2}(?:\([a-z]\))?)", flat, re.IGNORECASE):
            code = it.strip()
            if code not in found:
                found.append(code)
        if found:
            return "Item " + ", ".join(found[:6]), "Items: " + ", ".join(found[:8])
        return "", ""
    if form in ("4", "3"):
        m_name = re.search(r"rptOwnerName[^>]*>\s*([^<]+)", flat, re.IGNORECASE)
        name = m_name.group(1).strip() if m_name else ""
        if form == "4":
            code = re.search(r"transactionCode[^>]*>\s*([A-Z])", flat, re.IGNORECASE)
            code = code.group(1).upper() if code else ""
            shares = re.search(r"transactionShares[^>]*>.*?<value>\s*([\d,.]+)",
                               flat, re.IGNORECASE)
            sh = shares.group(1).strip() if shares else ""
            label = {"P": "BOUGHT", "S": "SOLD"}.get(code, code or "")
            parts = [p for p in (name, label, (sh + " sh" if sh else "")) if p]
            return ("Form 4: " + " ".join(parts)) if parts else "", ""
        return (f"Form 3: {name}") if name else "", ""
    return "", ""


def fetch_sec_exhibit_text(filing_url: str, max_chars: int = 3000, timeout: int = 20) -> str:
    """
    Press-release text (EX-99.x) from a filing folder, via the folder's
    index.json. Returns '' when there is nothing usable.

    The SEC requires a descriptive User-Agent; edgartools is NOT used here on
    purpose, so this keeps working even when its local cache is unavailable
    (which is also a silent failure mode of the primary-document path).
    """
    if not filing_url:
        return ""
    base = filing_url.rstrip("/")
    # Callers pass either the filing FOLDER or an …-index.htm page (EDGAR's
    # browse-edgar links point at the index page), so drop a trailing document
    # name before asking for the folder's index.json.
    if base.lower().endswith((".htm", ".html", ".txt")):
        base = base.rsplit("/", 1)[0]
    try:
        resp = requests.get(base + "/index.json",
                            headers={"User-Agent": SEC_USER_AGENT}, timeout=timeout)
        resp.raise_for_status()
        items = ((resp.json() or {}).get("directory") or {}).get("item") or []
    except Exception:
        return ""
    names = [str(it.get("name") or "") for it in items]

    def _usable(n):
        low = n.lower()
        return low.endswith((".htm", ".html", ".txt"))

    # Prefer the press-release exhibit, then any HTML document that is not the
    # index, XBRL R-file, or raw full-submission accession .txt (which starts
    # with any 10-digit CIK like 0001193125-26-123456.txt and contains SGML headers).
    picks = [n for n in names if _usable(n) and re.search(r"ex[-_]?99", n, re.I)]
    if not picks:
        picks = [n for n in names if n.lower().endswith((".htm", ".html"))
                 and not re.search(r"(?:^|[-_])(?:index|r\d+)|^\d{10}-\d{2}-\d{6}", n, re.I)]
    for name in picks[:2]:
        try:
            doc = requests.get(f"{base}/{name}",
                               headers={"User-Agent": SEC_USER_AGENT}, timeout=timeout)
            doc.raise_for_status()
            text = re.sub(r"\s+", " ", strip_tags(doc.text)).strip()
            text = re.sub(
                r"^(?:EX-\d+(?:\.\d+)?\s+\d+\s+\S+\.htm\s*)?"
                r"(?:EXHIBIT\s+\d+(?:\.\d+)?\s*){1,3}",
                "", text, flags=re.IGNORECASE).strip()
        except Exception:
            continue
        # A cover page is short; the press release is not.
        if len(text) > 200:
            return text[:max_chars]
    return ""




def _sec_ticker_to_cik(ticker):
    """Resolve a US ticker symbol to a 10-digit SEC CIK using SEC's official map."""
    sym = str(ticker or "").strip().upper()
    if not sym:
        return ""
    if state._SEC_TICKER_CIK_CACHE is None:
        resp = requests.get(
            "https://www.sec.gov/files/company_tickers.json",
            headers={"User-Agent": SEC_USER_AGENT},
            timeout=20,
        )
        resp.raise_for_status()
        raw = resp.json() or {}
        cmap = {}
        for row in raw.values():
            tk = str(row.get("ticker") or "").strip().upper()
            cik_str = str(row.get("cik_str") or "").strip()
            if tk and cik_str:
                cmap[tk] = cik_str.zfill(10)
        state._SEC_TICKER_CIK_CACHE = cmap
    return state._SEC_TICKER_CIK_CACHE.get(sym, "") or state._SEC_TICKER_CIK_CACHE.get(sym.replace(".", "-"), "")


def _fetch_sec_filings_json(ticker, since_dt, conn=None):
    """
    Fetch SEC filings directly from SEC's official JSON submissions API
    (`data.sec.gov/submissions/CIK{cik}.json`).

    Why this beats date-only edgartools:
      * gives exact to-the-second `acceptanceDateTime` (UTC -> ET), eliminating
        the noon-ET bug that silently dropped after-hours 6-Ks / 13Gs / 13Ds;
      * works with plain `requests` even when `edgartools` is not installed;
      * enriches 6-K / 8-K filings with Exhibit 99.x press-release text.
    """
    cik10 = _sec_ticker_to_cik(ticker)
    if not cik10:
        return []
    resp = requests.get(
        f"https://data.sec.gov/submissions/CIK{cik10}.json",
        headers={"User-Agent": SEC_USER_AGENT},
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json() or {}
    company_name = str(data.get("name") or ticker).strip()
    cik_num = str(int(cik10))
    recent = (data.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    dates = recent.get("filingDate") or []
    acc_times = recent.get("acceptanceDateTime") or []
    accs = recent.get("accessionNumber") or []
    prim_docs = recent.get("primaryDocument") or []
    allowed = set(SEC_FORMS)
    since_day = since_dt.astimezone(EASTERN).strftime("%Y-%m-%d") if since_dt else ""
    items = []
    for i, form in enumerate(forms):
        if form not in allowed:
            continue
        filed = str(dates[i] if i < len(dates) else "")
        acc_dt = str(acc_times[i] if i < len(acc_times) else "")
        # Exact acceptanceDateTime (UTC -> ET) when present; else calendar filingDate.
        pub_raw = acc_dt or filed
        pub_dt = _parse_pub(pub_raw)
        if since_dt is not None:
            if pub_dt is not None:
                if _pub_before_since(pub_raw, pub_dt, since_dt):
                    continue
            elif filed and since_day and filed < since_day:
                continue
        acc = str(accs[i] if i < len(accs) else "").strip()
        url = (f"https://www.sec.gov/Archives/edgar/data/{cik_num}/"
               f"{acc.replace('-', '')}/") if acc else ""
        title = f"{company_name} - {form} filed {filed}"
        snippet = ""
        already_seen = (conn is not None
                        and not is_new(conn, ticker, "SEC",
                                       acc or f"{form}-{filed}", title))
        if form in ("6-K", "6-K/A", "8-K", "8-K/A") and url and not already_seen:
            try:
                exhibit = fetch_sec_exhibit_text(url)
                if not exhibit and i < len(prim_docs) and prim_docs[i]:
                    doc = requests.get(f"{url}{prim_docs[i]}",
                                       headers={"User-Agent": SEC_USER_AGENT},
                                       timeout=15)
                    if doc.ok:
                        suffix, snippet = _extract_sec_substance(
                            form, strip_tags(doc.text))
                        if suffix:
                            title = f"{company_name} - {form}: {suffix}"
                if exhibit:
                    snippet = exhibit[:300]
                    title = f"{company_name} - {form}: {exhibit[:130]}"
            except Exception as exc:
                print(f"  [warn] SEC {ticker} {form} enrichment failed: {exc}",
                      file=sys.stderr)
        date_et = (pub_dt.astimezone(EASTERN).strftime("%Y-%m-%d %H:%M:%S")
                   if (pub_dt and acc_dt) else filed)
        items.append({
            "source": "SEC",
            "ticker": ticker,
            "id": acc or f"{form}-{filed}",
            "title": title,
            "url": url,
            "date": date_et,
            "lang": "en",
            "snippet": snippet,
            "form": form,
            "company": company_name,
        })
    return items


def fetch_sec_filings(ticker: str, since_dt: datetime | None, conn: Any = None) -> list[dict[str, Any]] | None:
    """
    SEC filings for this ticker filed since since_dt.

    Uses SEC's official submissions JSON API first (exact acceptanceDateTime,
    no noon-ET after-hours loss, works without edgartools), falling back to
    edgartools if the JSON request fails.

    Returns a list of items, or None if the fetch FAILED (so the caller knows
    NOT to advance the delta timestamp and risk missing news).
    """
    try:
        return _fetch_sec_filings_json(ticker, since_dt, conn=conn)
    except Exception as json_exc:
        if not state.SEC_AVAILABLE:
            print(f"  [error] SEC {ticker}: {json_exc}", file=sys.stderr)
            return None
        print(f"  [warn] SEC JSON {ticker} failed ({json_exc}); trying edgartools...",
              file=sys.stderr)
    items = []
    try:
        state.set_identity(SEC_IDENTITY)
        company = state.Company(ticker)
        filings = company.get_filings(form=SEC_FORMS)
        since_str = since_dt.strftime("%Y-%m-%d") if since_dt is not None else ""
        cik = str(getattr(company, "cik", "") or "").strip()
        for f in filings:
            filed = str(getattr(f, "filing_date", "") or "")
            if filed and since_str and filed < since_str:
                continue
            form = getattr(f, "form", "") or ""
            company_name = getattr(f, "company", "") or ticker
            acc = str(getattr(f, "accession_no", "") or "").strip()
            if acc and cik:
                url = (f"https://www.sec.gov/Archives/edgar/data/{cik}/"
                       f"{acc.replace('-', '')}/")
            else:
                url = ""
            title = f"{company_name} - {form} filed {filed}"
            snippet = ""
            already_seen = (conn is not None
                            and not is_new(conn, ticker, "SEC",
                                           acc or f"{form}-{filed}", title))
            if form in ("6-K", "6-K/A", "8-K", "8-K/A", "4", "3") and not already_seen:
                try:
                    text = f.text()
                    suffix, snippet = _extract_sec_substance(form, text)
                    if not snippet and form in ("6-K", "6-K/A", "8-K", "8-K/A") and url:
                        exhibit = fetch_sec_exhibit_text(url)
                        if exhibit:
                            snippet = exhibit[:300]
                            suffix = exhibit[:130]
                    if suffix:
                        title = f"{company_name} - {form}: {suffix}"
                except Exception as exc:
                    print(f"  [warn] SEC {ticker} {form} enrichment failed: {exc}",
                          file=sys.stderr)
            items.append({
                "source": "SEC",
                "ticker": ticker,
                "id": acc or f"{form}-{filed}",
                "title": title,
                "url": url,
                "date": filed,
                "lang": "en",
                "snippet": snippet,
                "form": form,
                "company": company_name,
            })
    except Exception as exc:
        print(f"  [error] SEC {ticker}: {exc}", file=sys.stderr)
        return None
    return items



def sec_validate_due() -> bool:
    """Run the (informational) SEC coverage check at most once a week -
    it costs one EDGAR request per ticker, which adds up at 15 tickers."""
    data = _read_json(state.SEC_VALIDATE_FILE, {})
    last = str(data.get("last") or "")
    if not last:
        return True
    try:
        return (datetime.strptime(last, "%Y-%m-%d").date()
                < (datetime.now(EASTERN) - timedelta(days=7)).date())
    except Exception:
        return True


def validate_sec_tickers(tickers: list[str]) -> set[str]:
    """Log which tickers resolve in SEC EDGAR (non-fatal)."""
    if not state.SEC_AVAILABLE:
        print("  [warn] edgartools not installed - skipping SEC coverage check.")
        return set()
    resolved = set()
    unresolved = []
    # Only US-style symbols: EDGAR has nothing for 0700.HK / 7203.T / MC.PA, and
    # asking anyway burned a request and printed a "could not resolve" error for
    # every non-US ticker, once a week, forever.
    checkable = [t for t in tickers if US_SYMBOL_RE.match(t or "")]
    try:
        state.set_identity(SEC_IDENTITY)
        for ticker in checkable:
            try:
                company = state.Company(ticker)
                cik = str(getattr(company, "cik", "") or "").strip()
                name = str(getattr(company, "name", "") or ticker)
                if cik:
                    resolved.add(ticker)
                    print(f"  [sec] {ticker}: OK (CIK {cik}, {name})")
                else:
                    unresolved.append(ticker)
            except Exception as exc:
                unresolved.append(ticker)
                print(f"  [sec] {ticker}: could not resolve in SEC EDGAR ({exc})",
                      file=sys.stderr)
    except Exception as exc:
        print(f"  [warn] SEC coverage check failed: {exc}", file=sys.stderr)
        return resolved
    if unresolved:
        print(f"  [sec] No SEC coverage for: {', '.join(unresolved)} "
              f"(these tickers will only get news feeds).")
    return resolved
